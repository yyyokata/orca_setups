#!/usr/bin/env python3
"""Generic 0-Token CI / MR observer (ci_watch.py).

Replaces high-frequency LLM polling for merge-request CI status. Waiting
periods consume zero LLM tokens:
  - Normal running/pending (< stale_minutes): exit 0 silently.
  - Stale running/pending (>= stale_minutes, < max_wait_hours): optionally
    probes the underlying pipeline/check via the configured provider.
    * Still active/queued -> exit 0 silently.
    * Already terminal while MR checks look stuck -> wake bot and remove.
  - Terminal states (merged/closed, HEAD SHA changed, conflict detected,
    required check failed, all required checks passed with conflict=false,
    or total wait >= max_wait_hours): sends one native background status
    notification via `orca orchestration send --from orca:background-tasks`
    to the active item chat (owner/open verified) or the bot's Home Chat,
    and removes the watch once notification succeeds. Never creates a new
    chat and never uses a pseudo-sender handoff.
  - Transient provider/CLI failures: fail-safe (retain watch, no false alert);
    only alerts once after >= 5 consecutive failures.

CI providers are pluggable:
  - `github`: uses the GitHub CLI (`gh`) for pull requests and Actions runs.
  - `cli`: runs user-configured JSON commands for status/probe/log and maps
    their output into the normalized status schema below.

Normalized status schema (returned by providers):
  {
    "merge_request": {
      "status": "open|merged|closed|...",
      "head_sha": "<commit sha>",
      "source_branch": "<branch>",
      "url": "<mr url>",
      "title": "<mr title>"
    },
    "conflict": true|false,
    "checks": [
      {
        "id": "<id>",
        "name": "<check name>",
        "status": "queued|pending|in_progress|running|completed|...",
        "conclusion": "success|failure|cancelled|timed_out|...",
        "required": true,
        "details_url": "<url>",
        "description": "<text>",
        "updated_at": "<iso timestamp>"
      }
    ],
    "truncated": false
  }

The `cli` provider reads a JSON config (via --provider-config or
CI_WATCH_PROVIDER_CONFIG) with command templates:
  {
    "provider": "cli",
    "status_command": ["ci-cli", "mr", "status", "{repo}", "{mr}", "--json"],
    "status_path": "data",
    "probe_command": ["ci-cli", "check", "get", "{repo}", "{check_id}", "--json"],
    "probe_path": "data",
    "log_command": ["ci-cli", "check", "log", "{repo}", "{check_id}"],
    "timeout_seconds": 60
  }
Placeholders: {repo}, {mr}, {sha}, {check_id}, {check_name}, {details_url}.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from typing import Any, Callable
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import work_ledger_client as wlc


def _load_local_profile() -> dict[str, Any]:
    path = os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json")
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROFILE = _load_local_profile()
_CFG = _PROFILE.get("ci_watch") if isinstance(_PROFILE.get("ci_watch"), dict) else {}
HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca"))

DEFAULT_STATE_FILE = os.environ.get(
    "CI_WATCH_STATE_FILE",
    str(_CFG.get("state_file") or os.path.join(ORCA_ROOT, "state", "ci-watch.json")),
)
DEFAULT_LOCK_FILE = "/tmp/orca-ci-watch.lock"
DEFAULT_LOG_FILE = os.environ.get(
    "CI_WATCH_LOG_FILE",
    str(_CFG.get("log_file") or os.path.join(ORCA_ROOT, "state", "ci-watch.log")),
)
DEFAULT_PROVIDER = str(_CFG.get("default_provider") or "github")
PROBE_EVENT_PREFIX = str(_CFG.get("probe_event_prefix") or "probe")
PROBE_STATE_PREFIX = str(_CFG.get("probe_state_prefix") or "probe")
PROBE_LABEL = str(_CFG.get("probe_label") or "Provider")
MR_SEP = str(_CFG.get("mr_separator") or "#")
PROVIDER_PLUGINS_DIR = os.environ.get("ORCA_CI_WATCH_PROVIDERS_DIR") or str(
    _CFG.get("provider_plugins_dir") or os.path.expanduser("~/.orca/local-providers")
)
EXTRA_ENV = _CFG.get("extra_env") if isinstance(_CFG.get("extra_env"), dict) else {}
WAKE_NOTICE_FIRST_LINE = "单向 0-Token 通知（由 ci_watch 自动投递到本会话），无需回复。"

DEFAULT_MAX_WAIT_HOURS = 5.0
DEFAULT_STALE_MINUTES = 45.0
CONSECUTIVE_ERROR_ALERT_THRESHOLD = 5

CST = dt.timezone(dt.timedelta(hours=8))

SAFE_PATH_DIRS = [
    os.path.join(ORCA_ROOT, "cli", "bin"),
    os.path.join(HOME, ".local", "bin"),
    os.path.join(HOME, ".local", "lib", "node", "bin"),
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
]

SUCCESS_CHECK_CONCLUSIONS = frozenset({
    "success",
    "succeeded",
    "passed",
    "neutral",
    "skipped",
})

FAILURE_CHECK_CONCLUSIONS = frozenset({
    "failed",
    "failure",
    "cancelled",
    "canceled",
    "timed_out",
    "timeout",
    "action_required",
    "error",
    "startup_failure",
    "stale",
})

RUNNING_CHECK_STATUSES = frozenset({
    "queued",
    "queuing",
    "in_progress",
    "pending",
    "running",
    "waiting",
    "created",
    "blocking",
    "requested",
})

CLOSED_MR_STATUSES = frozenset({
    "merged",
    "closed",
    "abandoned",
    "declined",
})

ACTIVE_PROBE_STATES = frozenset({
    "active",
    "queued",
    "queuing",
    "pending",
    "waiting",
    "running",
    "in_progress",
    "requested",
    "created",
})

TERMINAL_PROBE_STATES = frozenset({
    "terminal",
    "completed",
    "success",
    "succeeded",
    "passed",
    "failed",
    "failure",
    "cancelled",
    "canceled",
    "timed_out",
    "timeout",
    "skipped",
    "neutral",
    "error",
})

ACTION_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?")

CmdRunner = Callable[[list[str], int, dict[str, str] | None], tuple[int, str, str]]

ORCA_CALLER_IDENTITY_ENV_KEYS = (
    "ORCA_AGENT_SESSION_ID",
    "ORCA_SESSION_ID",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_AGENT_PANE",
    "ORCA_PANE_KEY",
    "ORCA_AGENT_LAUNCH",
    "ORCA_AGENT_LAUNCH_TOKEN",
    "ORCA_AGENT_SESSION_TOOL_TOKEN",
    "ORCA_SHARED_TOOL_PROCESS_PROVIDER",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_CHAT_ID",
    "ORCA_STRUCTURED_SESSION",
    "ORCA_BOT_TOOLS_TOKEN",
    "ORCA_CHAT_SCRATCH_DIR",
    "CLAUDECODE",
)
ORCA_CALLER_IDENTITY_ENV_PREFIXES = ("CLAUDE_CODE_",)


def _is_caller_identity_env_key(key: str) -> bool:
    return key in ORCA_CALLER_IDENTITY_ENV_KEYS or key.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES)


def build_cron_env(strip_session_id: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("HOME", HOME)
    env.setdefault("TZ", "Asia/Shanghai")

    existing = [p for p in env.get("PATH", "").split(":") if p]
    merged: list[str] = []
    for d in SAFE_PATH_DIRS + existing:
        if d not in merged:
            merged.append(d)
    env["PATH"] = ":".join(merged)

    default_orca = os.path.join(ORCA_ROOT, "cli", "bin", "orca")
    orca_bin = env.get("ORCA_CLI_COMMAND") or default_orca
    if not os.path.exists(orca_bin):
        orca_bin = "orca"
    env["ORCA_CLI_COMMAND"] = orca_bin
    for k, v in EXTRA_ENV.items():
        env.setdefault(str(k), str(v))

    if strip_session_id:
        for key in list(env.keys()):
            if _is_caller_identity_env_key(key):
                env.pop(key, None)
    return env


def get_orca_bin(env: dict[str, str]) -> str:
    return env.get("ORCA_CLI_COMMAND") or "orca"


def run_cmd_default(
    cmd: list[str],
    timeout: int = 60,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, "", str(exc)


def utc_now() -> dt.datetime:
    return dt.datetime.now(tz=dt.timezone.utc)


def format_iso(ts: dt.datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    return ts.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(raw: str | None) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def normalize_repo(repo: str) -> str:
    r = repo.strip().strip("/")
    if r.endswith(".git"):
        r = r[:-4]
    if not r or "/" not in r:
        raise ValueError(f"invalid --repo '{repo}': expected '<owner/repo>'")
    return r


def normalize_mr(mr: str | int) -> str:
    text = str(mr).strip().lstrip("!#")
    if not text.isdigit():
        raise ValueError(f"invalid --mr '{mr}': expected positive integer MR number")
    return str(int(text))


def normalize_sha(sha: str) -> str:
    s = sha.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{6,40}", s):
        raise ValueError(f"invalid --sha '{sha}': expected 6-40 hex commit SHA")
    return s


def normalize_bot_name(bot: str) -> str:
    b = bot.strip()
    if b.startswith("bot:"):
        b = b[4:].strip()
    if not b:
        raise ValueError("invalid --bot: must be non-empty")
    return b


def watch_key(repo: str, mr: str | int) -> str:
    return f"{normalize_repo(repo)}#{normalize_mr(mr)}"


def shas_match(sha_a: str | None, sha_b: str | None) -> bool:
    a = (sha_a or "").strip().lower()
    b = (sha_b or "").strip().lower()
    if not a or not b:
        return True
    return a.startswith(b) or b.startswith(a)


def _state_lock_path(state_file: str) -> str:
    return f"{state_file}.lock"


def _ensure_parent_dir(file_path: str, mode: int = 0o700) -> None:
    parent = os.path.dirname(os.path.abspath(file_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
        try:
            os.chmod(parent, mode)
        except OSError:
            pass


def load_state(state_file: str) -> dict[str, Any]:
    if not os.path.exists(state_file):
        return {"version": 1, "watches": {}}
    with open(state_file, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise RuntimeError(f"corrupted state file {state_file}: root is not object")
    watches = data.get("watches")
    if watches is None:
        watches = {}
    if not isinstance(watches, dict):
        raise RuntimeError(f"corrupted state file {state_file}: watches is not object")
    return {"version": int(data.get("version") or 1), "watches": watches}


def save_state_atomic(state_file: str, state: dict[str, Any]) -> None:
    _ensure_parent_dir(state_file, mode=0o700)
    parent = os.path.dirname(os.path.abspath(state_file))
    fd, tmp_path = tempfile.mkstemp(prefix=".ci-watch-", suffix=".tmp", dir=parent)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, state_file)
        try:
            os.chmod(state_file, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def mutate_state(
    state_file: str,
    mutator: Callable[[dict[str, Any]], Any],
) -> Any:
    _ensure_parent_dir(state_file, mode=0o700)
    lock_path = _state_lock_path(state_file)
    with open(lock_path, "a+", encoding="utf-8") as lock_fp:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            state = load_state(state_file)
            result = mutator(state)
            save_state_atomic(state_file, state)
            return result
        finally:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def _probe_state_keys(prefix: str | None = None) -> tuple[str, str]:
    pref = str(prefix or PROBE_STATE_PREFIX)
    return f"last_{pref}_check_at", f"last_{pref}_summary"


def _normalize_str_list(values: Any) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def parse_extra_run_files(values: Any) -> dict[str, str]:
    """Parse repeatable --extra-run-file <run_id>=<file> bindings strictly."""
    out: dict[str, str] = {}
    if not values:
        return out
    if isinstance(values, dict):
        items = [(str(k), str(v)) for k, v in values.items()]
    else:
        if isinstance(values, str):
            values = [values]
        items = []
        for raw in values:
            text = str(raw)
            if "=" not in text:
                raise ValueError(f"invalid --extra-run-file '{text}': expected <run_id>=<file>")
            run_id, _, filename = text.partition("=")
            items.append((run_id, filename))
    for raw_run_id, raw_filename in items:
        run_id = raw_run_id.strip()
        filename = raw_filename.strip()
        if not run_id:
            raise ValueError("invalid --extra-run-file: run_id must be non-empty")
        if not filename:
            raise ValueError(f"invalid --extra-run-file '{run_id}=': file must be non-empty")
        out[run_id] = filename
    return out


def add_watch(
    state_file: str,
    *,
    repo: str,
    mr: str | int,
    sha: str,
    item: int,
    bot: str,
    max_wait_hours: float = DEFAULT_MAX_WAIT_HOURS,
    stale_minutes: float = DEFAULT_STALE_MINUTES,
    extra_runs: list[str] | None = None,
    extra_run_files: dict[str, str] | list[str] | None = None,
    require_checks: list[str] | None = None,
    chat: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    norm_repo = normalize_repo(repo)
    norm_mr = normalize_mr(mr)
    norm_sha = normalize_sha(sha)
    norm_bot = normalize_bot_name(bot)
    if item <= 0:
        raise ValueError(f"invalid --item '{item}': expected positive integer")
    if max_wait_hours <= 0:
        raise ValueError("--max-wait-hours must be > 0")
    if stale_minutes <= 0:
        raise ValueError("--stale-minutes must be > 0")
    norm_extra_runs = _normalize_str_list(extra_runs)
    norm_extra_run_files = parse_extra_run_files(extra_run_files)
    norm_require_checks = _normalize_str_list(require_checks)
    norm_chat = str(chat).strip() if chat is not None and str(chat).strip() else None
    if norm_chat and norm_chat.lower() == "new":
        norm_chat = None

    now_iso = format_iso(now or utc_now())
    key = watch_key(norm_repo, norm_mr)
    probe_key_at, probe_key_summary = _probe_state_keys()

    def _apply(state: dict[str, Any]) -> dict[str, Any]:
        prev = state["watches"].get(key)
        replaced_sha = prev.get("sha") if isinstance(prev, dict) else None
        entry = {
            "key": key,
            "repo": norm_repo,
            "mr": norm_mr,
            "sha": norm_sha,
            "item": int(item),
            "bot": norm_bot,
            "max_wait_hours": float(max_wait_hours),
            "stale_minutes": float(stale_minutes),
            "extra_runs": norm_extra_runs,
            "extra_run_pipelines": {},
            "extra_run_files": norm_extra_run_files,
            "require_checks": norm_require_checks,
            "chat": norm_chat,
            "created_at": now_iso,
            "last_change_at": now_iso,
            "last_polled_at": None,
            "last_fingerprint": None,
            "last_status_summary": "registered",
            "consecutive_errors": 0,
            "error_alerted": False,
            "last_error": None,
            "last_probe_check_at": None,
            "last_probe_summary": None,
            probe_key_at: None,
            probe_key_summary: None,
        }
        state["watches"][key] = entry
        return {
            "ok": True,
            "action": "replaced" if prev is not None else "added",
            "replaced_sha": replaced_sha,
            "entry": entry,
        }

    return mutate_state(state_file, _apply)


def remove_watch(state_file: str, *, repo: str, mr: str | int) -> dict[str, Any]:
    key = watch_key(repo, mr)

    def _apply(state: dict[str, Any]) -> dict[str, Any]:
        existed = state["watches"].pop(key, None) is not None
        return {"ok": True, "key": key, "removed": existed}

    return mutate_state(state_file, _apply)


def list_watches(state_file: str) -> list[dict[str, Any]]:
    state = load_state(state_file)
    watches = list(state["watches"].values())
    watches.sort(key=lambda w: (str(w.get("created_at") or ""), str(w.get("key") or "")))
    return watches


def _parse_json_output(rc: int, stdout: str, stderr: str, label: str) -> dict[str, Any]:
    if rc != 0:
        msg = (stderr or stdout or "").strip()[:300]
        raise RuntimeError(f"{label} failed (rc={rc}): {msg}")
    text = (stdout or "").strip()
    if not text:
        raise RuntimeError(f"{label} returned empty stdout")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("{")]
        payload = None
        for ln in reversed(lines):
            try:
                cand = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(cand, dict):
                payload = cand
                break
        if payload is None:
            raise RuntimeError(f"{label} invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} JSON root is not object")
    return payload


def _dotted_get(payload: Any, path: str | None) -> Any:
    if not path:
        return payload
    cur = payload
    for part in str(path).split("."):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise RuntimeError(f"JSON path '{path}' missing segment '{part}'")
    return cur


def _parse_bool(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"false", "0", "no", "off"}:
            return False
        if low in {"true", "1", "yes", "on"}:
            return True
    return default


def normalize_status_payload(data: Any, *, required_checks: list[str] | None = None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RuntimeError("status payload root is not object")
    mr = data.get("merge_request")
    if not isinstance(mr, dict):
        raise RuntimeError("status payload missing merge_request object")

    head_sha = (
        mr.get("head_sha")
        or mr.get("headSha")
        or mr.get("source_commit_id")
        or ""
    )
    norm_mr = {
        "status": str(mr.get("status") or "").strip().lower(),
        "head_sha": str(head_sha).strip().lower(),
        "source_branch": str(mr.get("source_branch") or mr.get("sourceBranch") or "").strip(),
        "url": str(mr.get("url") or "").strip(),
        "title": str(mr.get("title") or "").strip(),
    }

    raw_checks = data.get("checks")
    if raw_checks is None:
        raw_checks = []
    if not isinstance(raw_checks, list):
        raise RuntimeError("status payload checks is not a list")

    required_set = None
    if isinstance(required_checks, list) and required_checks:
        required_set = {str(x).strip() for x in required_checks}

    checks: list[dict[str, Any]] = []
    for item in raw_checks:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "").strip()
        if not name:
            continue
        status = str(item.get("status") or "").strip().lower()
        conclusion = str(item.get("conclusion") or item.get("state") or "").strip().lower()
        if not status:
            status = "completed" if conclusion else "pending"
        if status in SUCCESS_CHECK_CONCLUSIONS or status in FAILURE_CHECK_CONCLUSIONS:
            if not conclusion:
                conclusion = status
            status = "completed"
        req = item.get("required")
        has_req = "required" in item
        if required_set is not None:
            required = name in required_set
        elif not has_req:
            required = True
        elif req is None:
            required = None
        else:
            required = _parse_bool(req, default=True)
        checks.append({
            "id": str(item.get("id") or name),
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "required": required,
            "details_url": str(item.get("details_url") or item.get("detailsUrl") or "").strip(),
            "description": str(item.get("description") or "").strip(),
            "updated_at": str(item.get("updated_at") or item.get("updatedAt") or "").strip(),
        })

    conflict = data.get("conflict")
    if conflict is None and "conflict" in mr:
        conflict = mr.get("conflict")
    if conflict is not None:
        conflict = _parse_bool(conflict, default=False)

    return {
        "merge_request": norm_mr,
        "conflict": conflict,
        "checks": checks,
        "truncated": bool(data.get("truncated")),
    }


def _expand_command(template: list[Any], values: dict[str, str]) -> list[str]:
    out: list[str] = []
    for part in template:
        text = str(part)
        for key, val in values.items():
            text = text.replace("{" + key + "}", str(val))
        out.append(text)
    return out


def _clip(text: str | None, limit: int = 2000) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[-limit:]


class BaseProvider:
    name = "base"

    def fetch_status(
        self,
        repo: str,
        mr: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def probe_check(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        return {"state": "unknown", "status": "probe_unavailable", "detail": "", "url": ""}

    def fetch_extra_run(
        self,
        repo: str,
        mr: str,
        run_id: str,
        *,
        branch: str = "",
        pipeline_hint: str = "",
        pipeline_file: str = "",
        watched_sha: str = "",
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        return {
            "state": "unknown",
            "status": "unsupported",
            "passed": False,
            "failed": False,
            "detail": "provider does not support extra run queries",
            "url": "",
            "run_id": str(run_id),
        }

    def verify_ready_runs(
        self, repo: str, mr: str, *, branch: str, watched_sha: str,
        analysis: dict[str, Any], extra_statuses: dict[str, dict[str, Any]],
        env: dict[str, str], cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any] | None:
        return None

    def fetch_log(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any] | None:
        return None


class CliProvider(BaseProvider):
    name = "cli"

    def __init__(self, config: dict[str, Any]):
        self.config = dict(config or {})
        status_cmd = self.config.get("status_command")
        if not isinstance(status_cmd, list) or not status_cmd:
            raise ValueError("cli provider requires non-empty status_command list")
        self.status_command = status_cmd
        self.status_path = self.config.get("status_path")
        self.probe_command = self.config.get("probe_command")
        self.probe_path = self.config.get("probe_path")
        self.log_command = self.config.get("log_command")
        self.log_path = self.config.get("log_path")
        self.timeout = int(self.config.get("timeout_seconds") or 60)
        self.required_checks = self.config.get("required_checks")
        self.extra_env = self.config.get("env") if isinstance(self.config.get("env"), dict) else {}

    def _run_env(self, env: dict[str, str]) -> dict[str, str]:
        merged = dict(env)
        for k, v in self.extra_env.items():
            merged[str(k)] = str(v)
        return merged

    def fetch_status(
        self,
        repo: str,
        mr: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        cmd = _expand_command(self.status_command, {"repo": repo, "mr": mr})
        rc, out, err = cmd_runner(cmd, self.timeout, self._run_env(env))
        payload = _parse_json_output(rc, out, err, f"status {repo}#{mr}")
        data = _dotted_get(payload, self.status_path)
        return normalize_status_payload(data, required_checks=self.required_checks)

    def probe_check(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        if not isinstance(self.probe_command, list) or not self.probe_command:
            return {"state": "unknown", "status": "probe_unavailable", "detail": "", "url": ""}
        values = {
            "repo": repo,
            "mr": mr,
            "sha": watched_sha,
            "check_id": str(check.get("id") or ""),
            "check_name": str(check.get("name") or ""),
            "details_url": str(check.get("details_url") or ""),
        }
        cmd = _expand_command(self.probe_command, values)
        timeout = int(self.config.get("probe_timeout_seconds") or 45)
        rc, out, err = cmd_runner(cmd, timeout, self._run_env(env))
        payload = _parse_json_output(rc, out, err, f"probe {repo}#{mr} {values['check_name']}")
        data = _dotted_get(payload, self.probe_path)
        if not isinstance(data, dict):
            raise RuntimeError("probe payload is not object")
        state = str(data.get("state") or "").strip().lower()
        status = str(data.get("status") or data.get("conclusion") or "").strip().lower()
        if state in ACTIVE_PROBE_STATES:
            state = "active"
        elif state in TERMINAL_PROBE_STATES:
            state = "terminal"
        elif state not in {"active", "terminal", "unknown"}:
            if status in ACTIVE_PROBE_STATES:
                state = "active"
            elif status in TERMINAL_PROBE_STATES:
                state = "terminal"
            else:
                state = "unknown"
        return {
            "state": state,
            "status": status or state,
            "detail": str(data.get("detail") or data.get("description") or "").strip(),
            "url": str(data.get("url") or data.get("details_url") or "").strip(),
        }

    def fetch_log(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any] | None:
        if not isinstance(self.log_command, list) or not self.log_command:
            return None
        values = {
            "repo": repo,
            "mr": mr,
            "sha": watched_sha,
            "check_id": str(check.get("id") or ""),
            "check_name": str(check.get("name") or ""),
            "details_url": str(check.get("details_url") or ""),
        }
        cmd = _expand_command(self.log_command, values)
        timeout = int(self.config.get("log_timeout_seconds") or 45)
        rc, out, err = cmd_runner(cmd, timeout, self._run_env(env))
        if rc != 0:
            raise RuntimeError(f"log {repo}#{mr} failed (rc={rc}): {(err or out).strip()[:300]}")
        text = (out or "").strip()
        url = values["details_url"]
        if self.log_path or text.startswith("{"):
            try:
                payload = json.loads(text)
                data = _dotted_get(payload, self.log_path) if isinstance(payload, dict) else payload
                if isinstance(data, dict):
                    text = str(data.get("log_tail") or data.get("text") or data.get("log") or "")
                    url = str(data.get("url") or url)
            except Exception:
                pass
        return {"log_tail": _clip(text, 2000), "url": url}


class GitHubProvider(BaseProvider):
    name = "github"

    def __init__(self, config: dict[str, Any]):
        self.config = dict(config or {})
        self.gh_bin = str(self.config.get("gh_bin") or os.environ.get("GH_BIN") or "gh")
        self.required_checks = self.config.get("required_checks")
        self.max_checks = int(self.config.get("max_checks") or 100)
        self.timeout = int(self.config.get("timeout_seconds") or 60)

    def fetch_status(
        self,
        repo: str,
        mr: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        cmd = [
            self.gh_bin,
            "pr",
            "view",
            str(mr),
            "--repo",
            repo,
            "--json",
            "number,state,headRefOid,headRefName,url,title,mergeable,statusCheckRollup",
        ]
        rc, out, err = cmd_runner(cmd, self.timeout, env)
        payload = _parse_json_output(rc, out, err, f"gh pr view {repo}#{mr}")
        state = str(payload.get("state") or "").strip().lower()
        mergeable = str(payload.get("mergeable") or "").strip().upper()
        rollup = payload.get("statusCheckRollup")
        if not isinstance(rollup, list):
            rollup = []
        checks: list[dict[str, Any]] = []
        for item in rollup:
            if not isinstance(item, dict):
                continue
            typename = str(item.get("__typename") or "")
            if typename == "StatusContext" or ("context" in item and "name" not in item):
                name = str(item.get("context") or "").strip()
                raw_state = str(item.get("state") or "").strip().lower()
                if raw_state in {"pending", "expected"}:
                    status, conclusion = "pending", ""
                elif raw_state in {"success", "failure", "error"}:
                    status = "completed"
                    conclusion = "success" if raw_state == "success" else ("failure" if raw_state == "failure" else "error")
                else:
                    status, conclusion = raw_state or "pending", ""
                details_url = str(item.get("targetUrl") or "").strip()
                updated_at = str(item.get("updatedAt") or "").strip()
            else:
                name = str(item.get("name") or "").strip()
                status = str(item.get("status") or "pending").strip().lower()
                conclusion = str(item.get("conclusion") or "").strip().lower()
                details_url = str(item.get("detailsUrl") or item.get("targetUrl") or "").strip()
                updated_at = str(item.get("completedAt") or item.get("startedAt") or "").strip()
            if not name:
                continue
            checks.append({
                "id": str(item.get("databaseId") or item.get("id") or name),
                "name": name,
                "status": status,
                "conclusion": conclusion,
                "required": True,
                "details_url": details_url,
                "description": str(item.get("description") or "").strip(),
                "updated_at": updated_at,
            })
        data = {
            "merge_request": {
                "status": state,
                "head_sha": str(payload.get("headRefOid") or "").strip().lower(),
                "source_branch": str(payload.get("headRefName") or "").strip(),
                "url": str(payload.get("url") or "").strip(),
                "title": str(payload.get("title") or "").strip(),
            },
            "conflict": mergeable in {"CONFLICTING", "DIRTY"},
            "checks": checks,
            "truncated": len(checks) >= self.max_checks,
        }
        return normalize_status_payload(data, required_checks=self.required_checks)

    def probe_check(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any]:
        details_url = str(check.get("details_url") or "")
        match = ACTION_RUN_URL_RE.search(details_url)
        if not match:
            return {"state": "unknown", "status": "probe_unavailable", "detail": "", "url": details_url}
        run_id = match.group(1)
        cmd = [
            self.gh_bin,
            "run",
            "view",
            run_id,
            "--repo",
            repo,
            "--json",
            "status,conclusion,url",
        ]
        rc, out, err = cmd_runner(cmd, 45, env)
        try:
            payload = _parse_json_output(rc, out, err, f"gh run view {run_id}")
        except RuntimeError as exc:
            return {"state": "unknown", "status": "probe_error", "detail": str(exc)[:200], "url": details_url}
        raw_status = str(payload.get("status") or "").strip().lower()
        conclusion = str(payload.get("conclusion") or "").strip().lower()
        if raw_status in {"completed", "complete"} or conclusion:
            state = "terminal"
        elif raw_status in ACTIVE_PROBE_STATES or raw_status in {"queued", "in_progress", "waiting", "pending", "requested"}:
            state = "active"
        else:
            state = "unknown"
        return {
            "state": state,
            "status": conclusion or raw_status or "unknown",
            "detail": "",
            "url": str(payload.get("url") or details_url),
        }

    def fetch_log(
        self,
        repo: str,
        mr: str,
        check: dict[str, Any],
        watched_sha: str,
        *,
        env: dict[str, str],
        cmd_runner: CmdRunner = run_cmd_default,
    ) -> dict[str, Any] | None:
        details_url = str(check.get("details_url") or "")
        match = ACTION_RUN_URL_RE.search(details_url)
        if not match:
            return None
        run_id = match.group(1)
        cmd = [self.gh_bin, "run", "view", run_id, "--repo", repo, "--log-failed"]
        rc, out, err = cmd_runner(cmd, 45, env)
        if rc != 0:
            raise RuntimeError(f"gh run view --log-failed failed (rc={rc}): {(err or out).strip()[:300]}")
        return {"log_tail": _clip(out, 2000), "url": details_url}


def load_provider_config(config_ref: str | None) -> dict[str, Any]:
    raw = config_ref or os.environ.get("CI_WATCH_PROVIDER_CONFIG")
    if not raw:
        return {}
    text = raw.strip()
    if text.startswith("{"):
        data = json.loads(text)
    else:
        with open(os.path.expanduser(raw), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    if not isinstance(data, dict):
        raise RuntimeError("provider config root is not object")
    return data


def _load_provider_registry() -> dict[str, type]:
    registry: dict[str, type] = {
        "github": GitHubProvider,
        "cli": CliProvider,
    }
    plugin_dir = PROVIDER_PLUGINS_DIR
    if plugin_dir and os.path.isdir(plugin_dir):
        for filename in sorted(os.listdir(plugin_dir)):
            if not (filename.startswith("ci_watch_") and filename.endswith(".py")):
                continue
            path = os.path.join(plugin_dir, filename)
            try:
                mod_name = f"_ci_watch_plugin_{re.sub(r'[^A-Za-z0-9_]', '_', filename[:-3])}"
                spec = importlib.util.spec_from_file_location(mod_name, path)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except Exception:
                continue
            providers = getattr(mod, "PROVIDERS", None)
            if isinstance(providers, dict):
                for key, cls in providers.items():
                    if isinstance(key, str) and callable(cls):
                        registry[key.strip().lower()] = cls
            register = getattr(mod, "register", None)
            if callable(register):
                try:
                    register(registry)
                except Exception:
                    pass
    return registry


def build_provider(
    provider_name: str | None = None,
    config_ref: str | None = None,
) -> BaseProvider:
    config = load_provider_config(config_ref)
    name = provider_name or config.get("provider") or os.environ.get("CI_WATCH_PROVIDER") or DEFAULT_PROVIDER
    name = str(name).strip().lower()
    registry = _load_provider_registry()
    if name in registry:
        cls = registry[name]
        try:
            return cls(config)
        except TypeError:
            return cls()
    known = ", ".join(sorted(registry))
    raise ValueError(f"unknown CI provider '{name}': expected one of {known}")


def _gate_detail_entries(raw: Any) -> list[tuple[str, str, bool]]:
    """Normalize gate detail containers into (name, reason, legacy_no_reason) tuples."""
    out: list[tuple[str, str, bool]] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            name = str(key or "").strip()
            if not name:
                continue
            if isinstance(value, dict):
                reason = str(value.get("reason") or value.get("Reason") or "").strip().lower()
            else:
                reason = str(value or "").strip().lower()
            out.append((name, reason, not reason))
        return out
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("Name") or "").strip()
                if not name:
                    continue
                reason = str(entry.get("reason") or entry.get("Reason") or "").strip().lower()
                out.append((name, reason, not reason))
            elif isinstance(entry, str):
                name, _, reason = entry.partition(":")
                name = name.strip()
                if not name:
                    continue
                reason = reason.strip().lower()
                out.append((name, reason, not reason))
    return out


def parse_mergeability_blocking(mergeability: dict[str, Any] | None) -> dict[str, Any]:
    """Return the single CI blocking truth from compact or non-compact mergeability.

    Supports compact ``failed_gates``/``pending_gates`` and non-compact
    ``checks`` entries with ``{name, passed, reason}``. Detailed gate/check
    reasons other than ``checks_failed`` (for example ``thread_unresolved`` or
    ``checks_pending``) never fall back to ``failed_checks`` as blocking.
    """
    merge = mergeability if isinstance(mergeability, dict) else {}
    auto_name = "checkAutomaticCheckPassed"
    pending_reasons = {"checks_pending", "pending"}
    top_reason = str(
        merge.get("reason") or merge.get("merge_reason") or ""
    ).strip().lower()

    checks = merge.get("checks")
    detail_auto: list[tuple[bool | None, str]] = []
    checks_present = False
    if isinstance(checks, list):
        for item in checks:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("Name") or "").strip()
            if not name:
                continue
            checks_present = True
            if name != auto_name:
                continue
            raw_passed = item.get("passed") if "passed" in item else item.get("Passed")
            if raw_passed is None:
                passed_val: bool | None = None
            elif isinstance(raw_passed, bool):
                passed_val = raw_passed
            else:
                text = str(raw_passed).strip().lower()
                if text in {"true", "1", "yes", "passed"}:
                    passed_val = True
                elif text in {"false", "0", "no"}:
                    passed_val = False
                else:
                    passed_val = None
            reason = str(item.get("reason") or item.get("Reason") or "").strip().lower()
            detail_auto.append((passed_val, reason))

    gate_failed = _gate_detail_entries(merge.get("failed_gates"))
    gate_pending = _gate_detail_entries(merge.get("pending_gates"))
    auto_failed_gates = [
        (reason, legacy)
        for name, reason, legacy in gate_failed
        if name == auto_name
    ]
    auto_pending_gates = [
        (reason, legacy)
        for name, reason, legacy in gate_pending
        if name == auto_name
    ]
    detailed_entries_present = checks_present or bool(gate_failed) or bool(gate_pending)

    blocked = False
    pending = top_reason in pending_reasons

    if detail_auto:
        for passed_val, reason in detail_auto:
            if passed_val is None or reason in pending_reasons:
                pending = True
            elif passed_val is False and reason == "checks_failed":
                blocked = True
    elif auto_failed_gates or auto_pending_gates:
        for reason, legacy in auto_failed_gates:
            if reason == "checks_failed":
                blocked = True
            elif reason in pending_reasons:
                pending = True
            elif legacy:
                blocked = True
        if auto_pending_gates:
            pending = True
    elif detailed_entries_present:
        if top_reason == "checks_failed":
            blocked = True
    else:
        if top_reason == "checks_failed":
            blocked = True
        elif top_reason in pending_reasons:
            pending = True
        elif top_reason not in {"thread_unresolved", "warning"}:
            failed_names = merge.get("failed_checks")
            if not isinstance(failed_names, list):
                failed_names = merge.get("merge_failed_checks")
            if isinstance(failed_names, list):
                for name in failed_names:
                    entry_name = str(name).split(":", 1)[0].strip()
                    if entry_name == auto_name:
                        blocked = True
                        break

    if not detailed_entries_present:
        if merge.get("merge_checks_pending") is True:
            pending = True
        if (
            merge.get("blocking_ci_failed") is True
            and not pending
            and top_reason not in {"thread_unresolved", "warning"}
        ):
            blocked = True

    return {
        "blocking_ci_failed": blocked,
        "merge_checks_pending": pending,
    }


def analyze_status(data: dict[str, Any]) -> dict[str, Any]:
    mr = data.get("merge_request") or {}
    checks = data.get("checks") if isinstance(data.get("checks"), list) else []

    mr_status = str(mr.get("status") or "").strip().lower()
    head_sha = str(mr.get("head_sha") or "").strip().lower()
    source_branch = str(mr.get("source_branch") or "").strip()
    mr_url = str(mr.get("url") or "").strip()
    mr_title = str(mr.get("title") or "").strip()
    conflict = data.get("conflict")
    if conflict is not None:
        conflict = bool(conflict)

    failed_required: list[dict[str, Any]] = []
    running_required: list[dict[str, Any]] = []
    passed_required: list[dict[str, Any]] = []
    unknown_required: list[dict[str, Any]] = []
    non_blocking_notes: list[dict[str, Any]] = []
    pending_failed: list[dict[str, Any]] = []

    fingerprint_rows: list[tuple[str, str, str, str, str]] = []
    for item in checks:
        if not isinstance(item, dict):
            continue
        has_required = "required" in item or "Required" in item
        req_raw = item.get("required") if "required" in item else item.get("Required")
        if not has_required:
            required: bool | None = True
        elif req_raw is None:
            required = None
        else:
            required = _parse_bool(req_raw, default=True)
        if required is False:
            continue
        status = str(item.get("status") or "").strip().lower()
        conclusion = str(item.get("conclusion") or "").strip().lower()
        name = str(item.get("name") or "").strip()
        updated_at = str(item.get("updated_at") or "").strip()
        fingerprint_rows.append((name, status, conclusion, updated_at, str(item.get("id") or "")))

        if status in RUNNING_CHECK_STATUSES:
            running_required.append(item)
        elif conclusion == "warning":
            non_blocking_notes.append(item)
        elif conclusion in FAILURE_CHECK_CONCLUSIONS or (
            conclusion and conclusion not in SUCCESS_CHECK_CONCLUSIONS
        ):
            if required is True:
                failed_required.append(item)
            else:
                pending_failed.append(item)
        elif conclusion in SUCCESS_CHECK_CONCLUSIONS:
            passed_required.append(item)
        else:
            unknown_required.append(item)

    failed_gates = data.get("failed_gates") if isinstance(data.get("failed_gates"), list) else []
    gate_names = [str(g.get("name") or "") for g in failed_gates if isinstance(g, dict)]
    auto_gates = [
        g
        for g in failed_gates
        if isinstance(g, dict) and str(g.get("name") or "") == "checkAutomaticCheckPassed"
    ]
    raw_mergeability = data.get("mergeability")
    if isinstance(raw_mergeability, dict) and raw_mergeability:
        merge_truth = parse_mergeability_blocking(raw_mergeability)
    else:
        merge_failed_checks = data.get("merge_failed_checks")
        if not isinstance(merge_failed_checks, list):
            merge_failed_checks = data.get("failed_checks") if isinstance(data.get("failed_checks"), list) else []
        merge_input: dict[str, Any] = {
            "failed_gates": failed_gates,
            "failed_checks": merge_failed_checks,
        }
        if isinstance(data.get("blocking_ci_failed"), bool):
            merge_input["blocking_ci_failed"] = data["blocking_ci_failed"]
        if isinstance(data.get("merge_checks_pending"), bool):
            merge_input["merge_checks_pending"] = data["merge_checks_pending"]
        merge_truth = parse_mergeability_blocking(merge_input)
    merge_pending = bool(merge_truth.get("merge_checks_pending"))
    merge_blocking = bool(merge_truth.get("blocking_ci_failed"))

    if merge_blocking:
        if pending_failed:
            failed_required.extend(pending_failed)
            pending_failed = []
        if not failed_required:
            auto_gate = auto_gates[0] if auto_gates else {}
            failed_required.append({
                "id": "",
                "name": str(auto_gate.get("name") or "checkAutomaticCheckPassed"),
                "status": "completed",
                "conclusion": str(auto_gate.get("reason") or "checks_failed"),
                "required": True,
                "details_url": "",
                "description": str(data.get("merge_reason_detail") or ""),
            })
    else:
        non_blocking_notes.extend(pending_failed)
        pending_failed = []

    fingerprint_rows.sort()
    fp_payload = json.dumps(
        {
            "mr_status": mr_status,
            "head_sha": head_sha,
            "conflict": conflict,
            "truncated": bool(data.get("truncated")),
            "merge_blocking": merge_blocking,
            "merge_pending": merge_pending,
            "gate_names": gate_names,
            "rows": fingerprint_rows,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()[:24]

    return {
        "mr_status": mr_status,
        "head_sha": head_sha,
        "source_branch": source_branch,
        "mr_url": mr_url,
        "mr_title": mr_title,
        "conflict": conflict,
        "no_conflict_ok": conflict is False,
        "truncated": bool(data.get("truncated")),
        "total_count": len(fingerprint_rows),
        "failed_required": failed_required,
        "running_required": running_required,
        "passed_required": passed_required,
        "unknown_required": unknown_required,
        "non_blocking_notes": non_blocking_notes,
        "blocking_ci_failed": merge_blocking,
        "merge_checks_pending": merge_pending,
        "failed_count_meta": int(data.get("failed_count_meta") or 0),
        "failed_names_meta": list(data.get("failed_names_meta") or []),
        "merge_reason_detail": str(data.get("merge_reason_detail") or ""),
        "failed_gates": list(failed_gates),
        "checks": checks,
        "fingerprint": fingerprint,
    }


def enrich_failed_checks(
    provider: BaseProvider,
    repo: str,
    mr: str,
    failed_checks: list[dict[str, Any]],
    sha: str,
    *,
    env: dict[str, str],
    cmd_runner: CmdRunner = run_cmd_default,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for idx, item in enumerate(failed_checks):
        cid = str(item.get("id") or "")
        name = str(item.get("name") or "unknown")
        conclusion = str(item.get("conclusion") or "failed")
        details_url = str(item.get("details_url") or "")
        desc = str(item.get("description") or "")
        row: dict[str, Any] = {
            "id": cid,
            "name": name,
            "conclusion": conclusion,
            "description": desc,
            "details_url": details_url,
            "log_url": details_url or None,
            "log_tail": "",
        }
        if idx < 3 and (cid or details_url):
            try:
                log_res = provider.fetch_log(
                    repo, mr, item, sha, env=env, cmd_runner=cmd_runner
                )
            except Exception:
                log_res = None
            if isinstance(log_res, dict):
                row["log_url"] = log_res.get("url") or row["log_url"]
                row["log_tail"] = _clip(str(log_res.get("log_tail") or ""), 1200)
        enriched.append(row)
    return enriched


def probe_checks(
    provider: BaseProvider,
    repo: str,
    mr: str,
    source_branch: str,
    watched_sha: str,
    checks: list[dict[str, Any]],
    *,
    env: dict[str, str],
    cmd_runner: CmdRunner = run_cmd_default,
) -> dict[str, Any]:
    terminal_findings: list[dict[str, Any]] = []
    active_findings: list[dict[str, Any]] = []
    unknown_findings: list[dict[str, Any]] = []

    for item in checks[:8]:
        check_name = str(item.get("name") or "unknown")
        check_id = str(item.get("id") or "")
        details_url = str(item.get("details_url") or "")
        try:
            probe_item = dict(item)
            probe_item.setdefault("source_branch", source_branch)
            res = provider.probe_check(
                repo, mr, probe_item, watched_sha, env=env, cmd_runner=cmd_runner
            )
        except Exception as exc:
            res = {
                "state": "unknown",
                "status": "probe_error",
                "detail": str(exc)[:200],
                "url": details_url,
            }
        if not isinstance(res, dict):
            res = {"state": "unknown", "status": "probe_invalid", "detail": "", "url": details_url}
        state = str(res.get("state") or "unknown").strip().lower()
        finding = {
            "source": "provider-probe",
            "check_name": check_name,
            "check_id": check_id,
            "status": str(res.get("status") or state),
            "detail": str(res.get("detail") or ""),
            "url": str(res.get("url") or details_url),
        }
        for extra_key in (
            "job_run_id",
            "pipeline_run_id",
            "pipeline_id",
            "pipeline",
            "fail_reason",
            "failed_step",
            "failed_job",
        ):
            if res.get(extra_key) not in (None, ""):
                finding[extra_key] = res.get(extra_key)
        if state == "terminal":
            terminal_findings.append(finding)
        elif state == "active":
            active_findings.append(finding)
        else:
            unknown_findings.append(finding)

    if terminal_findings:
        verdict = "terminal"
        summary = "; ".join(
            f"{f['check_name']}={f['status']}" for f in terminal_findings[:4]
        )
    elif active_findings:
        verdict = "active"
        summary = "; ".join(
            f"{f['check_name']}={f['status']}" for f in active_findings[:4]
        )
    else:
        verdict = "unknown"
        summary = "no_provider_status_resolved"

    return {
        "verdict": verdict,
        "terminal_findings": terminal_findings,
        "active_findings": active_findings,
        "unknown_findings": unknown_findings,
        "summary": summary,
    }


CLOSED_OR_MISSING_CHAT_ERROR_CODES = frozenset({
    "chat_not_found",
    "chat_closed",
    "session_closed",
    "session_not_found",
    "terminal_not_found",
    "consumer_fenced",
    "session_caller_unknown",
    "session_caller_not_live",
    "session_not_live",
    "bot_chat_not_found",
})


def _extract_error_code(text: str) -> str | None:
    """Return explicit JSON error.code only; human prose lines never participate."""
    obj = _try_parse_json_obj(text)
    if obj is None:
        return None
    err = obj.get("error")
    if not isinstance(err, dict):
        return None
    code = err.get("code")
    if not isinstance(code, str):
        return None
    code = code.strip()
    return code or None


def _is_closed_or_missing_chat_error(out: str, err: str) -> bool:
    """Judge only the explicit CLI JSON error.code enum; prose markers never count."""
    for text in (out, err):
        code = _extract_error_code(text)
        if code in CLOSED_OR_MISSING_CHAT_ERROR_CODES:
            return True
    return False


def _try_parse_json_obj(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else None
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
    return None


def _normalize_session_chat_id(value: Any) -> str:
    raw = str(value or "").strip()
    prefix = "orca_session_id:"
    if raw[: len(prefix)].lower() == prefix:
        raw = raw[len(prefix) :].strip()
    return raw


def _list_bot_open_chats(
    orca_bin: str,
    bot_name: str,
    env: dict[str, str],
    cmd_runner: CmdRunner,
) -> tuple[set[str] | None, str | None, str]:
    cmd = [orca_bin, "bot", "chats", "--bot", bot_name, "--json"]
    rc, out, err = cmd_runner(cmd, 30, env)
    if rc != 0:
        return None, None, f"bot chats rc={rc}: {(err or out).strip()[:200]}"
    payload = _try_parse_json_obj(out)
    if payload is None:
        return None, None, "bot chats returned non-JSON output"
    root = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    chats = root.get("chats")
    if not isinstance(chats, list):
        return None, None, "bot chats payload missing chats list"
    open_ids: set[str] = set()
    home_id: str | None = None
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        cid = _normalize_session_chat_id(chat.get("id"))
        if not cid or chat.get("closed") is True:
            continue
        open_ids.add(cid)
        if chat.get("home") is True and home_id is None:
            home_id = cid
    return open_ids, home_id, ""


def _item_belongs_to_bot(item: dict[str, Any], bot_name: str) -> bool:
    owner = item.get("owner")
    if not isinstance(owner, dict):
        return False
    accepted = {bot_name, f"bot:{bot_name}"}
    for key in ("name", "botId"):
        if str(owner.get(key) or "").strip() in accepted:
            return True
    return False


def _resolve_bot_delivery_target(
    orca_bin: str,
    bot_name: str,
    *,
    chat: str | None,
    item: int | str | None,
    env: dict[str, str],
    cmd_runner: CmdRunner,
) -> tuple[str | None, str, str | None, str]:
    explicit = _normalize_session_chat_id(chat)
    if explicit.lower() == "new":
        explicit = ""
    open_ids, home_id, chats_err = _list_bot_open_chats(orca_bin, bot_name, env, cmd_runner)
    if chats_err or open_ids is None:
        return None, "", None, chats_err or "bot chats unavailable"
    if explicit:
        if explicit in open_ids:
            return explicit, "explicit", home_id, ""
        return None, "new_chat_after_explicit_not_open", home_id, ""
    fallback = "home"
    item_num: int | None = None
    if item is not None:
        try:
            candidate = int(item)
        except (TypeError, ValueError):
            candidate = 0
        if candidate > 0:
            item_num = candidate
    if item_num is not None:
        cmd = [orca_bin, "bot", "item", "show", str(item_num), "--json"]
        rc, out, err = cmd_runner(cmd, 30, env)
        if rc == 0:
            payload = _try_parse_json_obj(out)
            root = payload.get("result") if isinstance(payload, dict) and isinstance(payload.get("result"), dict) else payload
            item_obj = root.get("item") if isinstance(root, dict) else None
            if isinstance(item_obj, dict) and _item_belongs_to_bot(item_obj, bot_name):
                chat_obj = item_obj.get("chat")
                item_chat_id = (
                    _normalize_session_chat_id(chat_obj.get("id")) if isinstance(chat_obj, dict) else ""
                )
                if item_chat_id and item_chat_id in open_ids:
                    return item_chat_id, "item_chat", home_id, ""
                fallback = "new_chat_after_closed_item_chat"
            else:
                fallback = "home_after_item_owner_mismatch"
        else:
            fallback = "home_after_item_lookup_failed"
    if fallback.startswith("new_chat"):
        return None, fallback, home_id, ""
    if home_id:
        return home_id, fallback, home_id, ""
    return None, "", None, f"no active chat for bot:{bot_name} (Home Chat unavailable)"


def send_handoff(
    orca_bin: str,
    bot_name: str,
    subject: str,
    body: str,
    *,
    chat: str | None = None,
    item: int | str | None = None,
    env: dict[str, str],
    cmd_runner: CmdRunner = run_cmd_default,
) -> tuple[bool, str]:
    bot = str(bot_name or "").strip()
    if bot.startswith("bot:"):
        bot = bot[4:].strip()
    if not bot:
        return False, "invalid bot name for wake-up delivery"
    delivery_env = {
        k: v for k, v in (env or {}).items() if not _is_caller_identity_env_key(k)
    }

    def _validate_send(rc: int, out: str, err: str) -> tuple[bool, str, str]:
        combined = f"{err or ''}\n{out or ''}".strip()
        if rc != 0:
            return False, f"rc={rc}: {(err or out).strip()[:300]}", combined
        payload = _try_parse_json_obj(out)
        if payload is None:
            return False, f"invalid JSON output: {(out or '').strip()[:200]}", combined
        if payload.get("ok") is not True:
            err_obj = payload.get("error")
            if isinstance(err_obj, dict):
                err_msg = f"{err_obj.get('code') or ''}: {err_obj.get('message') or ''}".strip(": ")
            else:
                err_msg = str(err_obj or payload)
            return False, f"not ok: {err_msg[:300]}", combined
        result = payload.get("result")
        if not isinstance(result, dict):
            return False, "missing result object", combined
        message_id = result.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            return False, "missing result.messageId", combined
        return True, f"messageId={message_id.strip()}", combined

    def _send(target: str) -> tuple[bool, str, str]:
        cmd = [
            orca_bin,
            "orchestration",
            "send",
            "--from",
            "orca:background-tasks",
            "--to",
            f"orca_session_id:{target}",
            "--type",
            "status",
            "--subject",
            str(subject or ""),
            "--body",
            str(body or ""),
            "--json",
        ]
        rc, out, err = cmd_runner(cmd, 30, delivery_env)
        return _validate_send(rc, out, err)

    def _send_new_chat() -> tuple[bool, str, str]:
        cmd = [
            orca_bin,
            "orchestration",
            "send",
            "--from",
            "orca:background-tasks",
            "--to",
            f"bot:{bot}",
            "--chat",
            "new",
            "--type",
            "handoff",
            "--subject",
            str(subject or ""),
            "--body",
            str(body or ""),
            "--json",
        ]
        rc, out, err = cmd_runner(cmd, 30, delivery_env)
        return _validate_send(rc, out, err)

    target, source, home_id, resolve_err = _resolve_bot_delivery_target(
        orca_bin, bot, chat=chat, item=item, env=delivery_env, cmd_runner=cmd_runner
    )
    if source.startswith("new_chat"):
        ok_new, detail_new, _ = _send_new_chat()
        if ok_new:
            return True, f"chat=new ({source}): {detail_new}"
        return False, f"chat=new ({source}): {detail_new[:300]}"
    if not target:
        return False, f"target resolution failed: {resolve_err}"

    ok, detail, combined = _send(target)
    if ok:
        prefix = f"chat={target}"
        if source and source != "item_chat":
            prefix += f" ({source})"
        return True, f"{prefix}: {detail}" if detail else prefix
    if not _is_closed_or_missing_chat_error(combined, ""):
        return False, f"chat={target}: {detail[:300]}"

    if target != home_id:
        ok2, detail2, _ = _send_new_chat()
        if ok2:
            return True, f"chat=new fallback from chat={target}: {detail2}"
        return False, (
            f"chat=new fallback failed: {detail2[:220]} "
            f"(after chat={target}: {detail[:200]})"
        )
    return False, f"chat={target}: {detail[:300]}"


def _pipeline_hint_for_run(checks: list[dict[str, Any]], run_id: str) -> str:
    rid = str(run_id)
    for item in checks:
        if not isinstance(item, dict):
            continue
        url = str(item.get("details_url") or item.get("log_url") or "")
        if rid not in url:
            continue
        name = str(item.get("name") or "")
        m = re.match(r"^\[Pipeline\]\s*(.+?)\s*-\s*.+$", name)
        if m:
            return m.group(1).strip()
        ext = str(item.get("external_id") or "").strip()
        if ext:
            return ext
    return ""


def _normalize_extra_run_result(raw: Any, run_id: str) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    state = str(data.get("state") or "unknown").strip().lower()
    status = str(data.get("status") or "unknown").strip().lower()
    passed = bool(data.get("passed"))
    failed = bool(data.get("failed"))
    if state in ACTIVE_PROBE_STATES:
        state = "active"
    if state in {"succeeded", "success", "passed"}:
        state, status, passed = "terminal", state, True
    elif state in {
        "failed", "failure", "cancelled", "canceled", "rollbacked", "timed_out",
        "timeout", "rollback_failed", "cancel_failed", "skip_failed", "error",
    }:
        state, status, failed = "terminal", state, True
    elif state in {"completed", "done", "finished"}:
        state = "terminal"
    if state != "terminal":
        if status in ACTIVE_PROBE_STATES or status in RUNNING_CHECK_STATUSES:
            state = "active"
        elif status in {"succeeded", "success", "passed"}:
            state, passed = "terminal", True
        elif status in {
            "failed", "failure", "cancelled", "canceled", "rollbacked", "timed_out",
            "timeout", "rollback_failed", "cancel_failed", "skip_failed", "error",
        }:
            state, failed = "terminal", True
    if state == "terminal":
        if status in {"succeeded", "success", "passed"}:
            passed = True
        elif status in {
            "failed", "failure", "cancelled", "canceled", "rollbacked", "timed_out",
            "timeout", "rollback_failed", "cancel_failed", "skip_failed", "error",
        } or data.get("fail_reason") or data.get("failed_job") or data.get("failed_step"):
            failed = True
    return {
        "run_id": str(data.get("run_id") or run_id),
        "pipeline": str(data.get("pipeline") or ""),
        "pipeline_file": str(data.get("pipeline_file") or ""),
        "state": state,
        "status": status,
        "passed": passed and not failed,
        "failed": failed,
        "query_error": bool(data.get("query_error")) or status == "query_error",
        "detail": str(data.get("detail") or ""),
        "url": str(data.get("url") or ""),
        "fail_reason": str(data.get("fail_reason") or ""),
        "failed_job": str(data.get("failed_job") or ""),
        "failed_step": str(data.get("failed_step") or ""),
    }


def _callable_accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get(name)
    if param is not None:
        return param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def evaluate_extra_runs(
    provider: BaseProvider,
    repo: str,
    mr: str,
    run_ids: list[str],
    *,
    branch: str,
    checks: list[dict[str, Any]],
    watched_sha: str,
    env: dict[str, str],
    cmd_runner: CmdRunner = run_cmd_default,
    pipeline_cache: dict[str, str] | None = None,
    extra_run_files: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    cache = pipeline_cache if isinstance(pipeline_cache, dict) else {}
    run_files = extra_run_files if isinstance(extra_run_files, dict) else {}
    fetch_extra_run = provider.fetch_extra_run
    accepts_pipeline_file = _callable_accepts_kwarg(fetch_extra_run, "pipeline_file")
    for run_id in run_ids:
        rid = str(run_id)
        hinted = _pipeline_hint_for_run(checks, rid) or str(cache.get(rid) or "")
        file_hint = str(run_files.get(rid) or "").strip()
        kwargs: dict[str, Any] = {
            "branch": branch,
            "pipeline_hint": hinted,
            "watched_sha": watched_sha,
            "env": env,
            "cmd_runner": cmd_runner,
        }
        if file_hint and accepts_pipeline_file:
            kwargs["pipeline_file"] = file_hint
        try:
            raw = fetch_extra_run(repo, mr, rid, **kwargs)
        except Exception as exc:
            raw = {
                "state": "unknown",
                "status": "query_error",
                "passed": False,
                "failed": False,
                "query_error": True,
                "detail": str(exc)[:300],
                "run_id": rid,
            }
        norm = _normalize_extra_run_result(raw, rid)
        if norm.get("pipeline"):
            cache[rid] = str(norm["pipeline"])
        if norm.get("pipeline_file"):
            run_files[rid] = str(norm["pipeline_file"])
        results[rid] = norm
    return results


def evaluate_require_checks(
    patterns: list[str],
    checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for pattern in patterns:
        pat = str(pattern or "").strip()
        if not pat:
            continue
        try:
            rx = re.compile(pat, re.IGNORECASE)
            matched = [
                c for c in checks
                if isinstance(c, dict) and rx.search(str(c.get("name") or ""))
            ]
        except re.error:
            matched = [
                c for c in checks
                if isinstance(c, dict) and pat.lower() in str(c.get("name") or "").lower()
            ]
        row = {"pattern": pat, "status": "missing", "passed": False, "matched": []}
        if matched:
            row["matched"] = [str(c.get("name") or "") for c in matched]
            statuses = [(str(c.get("status") or "").lower(), str(c.get("conclusion") or "").lower()) for c in matched]
            if any(st in RUNNING_CHECK_STATUSES for st, _ in statuses):
                row["status"] = "running"
            elif all(concl in SUCCESS_CHECK_CONCLUSIONS for _, concl in statuses):
                row["status"] = "passed"
                row["passed"] = True
            elif any(concl in FAILURE_CHECK_CONCLUSIONS for _, concl in statuses):
                row["status"] = "failed"
            elif any(concl == "warning" for _, concl in statuses):
                row["status"] = "warning"
            else:
                row["status"] = "unknown"
        out.append(row)
    return out


def format_notification(
    event: str,
    entry: dict[str, Any],
    *,
    now: dt.datetime,
    analysis: dict[str, Any] | None = None,
    failed_details: list[dict[str, Any]] | None = None,
    probe_result: dict[str, Any] | None = None,
    error_detail: str | None = None,
    extra_result: dict[str, dict[str, Any]] | None = None,
    require_results: list[dict[str, Any]] | None = None,
    verify_result: dict[str, Any] | None = None,
) -> tuple[str, str]:
    repo = entry["repo"]
    mr = entry["mr"]
    sha = entry["sha"]
    item = entry["item"]
    mr_url = (analysis or {}).get("mr_url") or f"https://github.com/{repo}/pull/{mr}"
    repo_ref = f"{repo}{MR_SEP}{mr}"
    now_cst = now.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S CST")

    header_lines = [
        f"- **事件**: `{event}`",
        f"- **Item**: #{item}",
        f"- **仓库 / MR**: `{repo_ref}` ({mr_url})",
        f"- **监控 SHA**: `{sha}`",
        f"- **观测时间**: {now_cst}",
    ]
    if analysis and analysis.get("mr_title"):
        header_lines.append(f"- **MR 标题**: {analysis['mr_title']}")

    if event == "mr_closed_or_merged":
        st = (analysis or {}).get("mr_status") or "closed"
        subject = f"[CI终态] Item {item} {repo_ref} MR已{st}"
        body_lines = [
            *header_lines,
            f"- **MR 状态**: `{st}`",
            "",
            "MR 已进入终态，本地 CI 监控已自动摘除。请按 Item 状态核对收尾。",
        ]
    elif event == "head_sha_changed":
        new_sha = (analysis or {}).get("head_sha") or "unknown"
        subject = f"[CI终态] Item {item} {repo_ref} 远端HEAD已变更"
        body_lines = [
            *header_lines,
            f"- **远端最新 SHA**: `{new_sha}`",
            "",
            "远端分支 HEAD 已更新，原 SHA 监控已自动摘除。如需继续监控新提交，请用新 SHA 重新执行 `ci_watch.py add`。",
        ]
    elif event == "conflict_detected":
        subject = f"[CI终态] Item {item} {repo_ref} 检测到代码冲突"
        body_lines = [
            *header_lines,
            "- **冲突状态**: `conflict=true`",
            "- **checkNoConflict**: `false`",
            "",
            "检测到代码冲突，本地 CI 监控已自动摘除（终态禁轮询）。请立即对齐主干解决冲突并推送新 SHA。",
        ]
    elif event == "ci_failed":
        details = failed_details or []
        extra_failed = [
            v for v in (extra_result or {}).values()
            if v.get("failed") or (v.get("state") == "terminal" and not v.get("passed"))
        ]
        require_failed = [
            r for r in (require_results or [])
            if isinstance(r, dict) and r.get("status") == "failed"
        ]
        verify_failed = [
            p for p in ((verify_result or {}).get("runs") or [])
            if isinstance(p, dict) and p.get("state") == "failed"
        ]
        cnt = len(details) + len(extra_failed) + len(require_failed) + len(verify_failed) or 1
        subject = f"[CI终态] Item {item} {repo_ref} CI失败({cnt}项)"
        body_lines = [
            *header_lines,
            f"- **失败必过项数量**: {cnt}",
            "",
            "### 失败明细",
        ]
        if details:
            for d in details[:10]:
                parts = [f"`{d['name']}` ({d['conclusion']})"]
                if d.get("id"):
                    parts.append(f"check_id=`{d['id']}`")
                if d.get("log_url"):
                    parts.append(f"log={d['log_url']}")
                body_lines.append("- " + " · ".join(parts))
                if d.get("log_tail"):
                    body_lines.append("```text")
                    body_lines.append(str(d["log_tail"])[:1200])
                    body_lines.append("```")
        if extra_failed:
            body_lines.extend(["", "### 绑定 Run 失败明细"])
            for v in extra_failed[:10]:
                parts = [f"run_id=`{v.get('run_id')}`", f"status={v.get('status')}"]
                if v.get("detail"):
                    parts.append(f"detail={v['detail']}")
                if v.get("fail_reason"):
                    parts.append(f"fail_reason={v['fail_reason']}")
                if v.get("failed_job"):
                    parts.append(f"failed_job={v['failed_job']}")
                if v.get("failed_step"):
                    parts.append(f"failed_step={v['failed_step']}")
                if v.get("url"):
                    parts.append(f"url={v['url']}")
                body_lines.append("- " + " · ".join(parts))
        if require_failed:
            body_lines.extend(["", "### 必过 Check 失败明细"])
            for r in require_failed[:10]:
                matched = ", ".join(str(x) for x in (r.get("matched") or [])[:6]) or "(none)"
                body_lines.append(
                    f"- pattern=`{r.get('pattern')}` · status={r.get('status')} · matched={matched}"
                )
        if verify_failed:
            body_lines.extend(["", "### 补充 Pipeline Run 失败明细"])
            for p in verify_failed[:10]:
                parts = [f"pipeline=`{p.get('pipeline')}`", f"run_id=`{p.get('run_id')}`", f"status={p.get('status')}"]
                for key in ("detail", "fail_reason", "failed_job", "failed_step", "url"):
                    if p.get(key):
                        parts.append(f"{key}={p[key]}")
                body_lines.append("- " + " · ".join(parts))
        body_lines.extend([
            "",
            "本地 CI 监控已自动摘除（终态禁轮询）。请核查失败根因，区分本 MR 引入还是仓内既有问题后处置。",
        ])
    elif event == "ci_passed_ready":
        passed_n = len((analysis or {}).get("passed_required") or [])
        total_n = (analysis or {}).get("total_count") or passed_n
        subject = f"[CI终态] Item {item} {repo_ref} CI全绿且无冲突"
        body_lines = [
            *header_lines,
            "- **冲突状态**: `conflict=false`",
            "- **checkNoConflict**: `true`",
            f"- **Checks**: 全部必过项通过（passed={passed_n}, total={total_n}）",
        ]
        if extra_result:
            passed_runs = ", ".join(
                f"{rid}({v.get('status')})" for rid, v in extra_result.items() if v.get("passed")
            )
            body_lines.append(f"- **绑定 Run**: 全部终态通过（{passed_runs}）")
        if require_results:
            body_lines.append(
                "- **必过 Check**: 全部匹配通过（"
                + ", ".join(
                    f"{r.get('pattern')}->{','.join(str(x) for x in (r.get('matched') or [])[:2]) or 'matched'}"
                    for r in require_results
                )
                + "）"
            )
        if verify_result is not None:
            v_runs = [
                f"{p.get('pipeline')}({p.get('run_id')}:{p.get('status')})"
                for p in ((verify_result.get("runs") or [])[:10])
                if isinstance(p, dict) and p.get("state") != "nonblocking"
            ]
            body_lines.append(
                f"- **补充 Run 校验**: `{verify_result.get('state')}`"
                + (f"（{', '.join(v_runs)}）" if v_runs else "")
            )
        body_lines.extend([
            "",
            "本地 CI 监控已自动摘除，可按流程继续推进或转 Ready。",
        ])
    elif event in ("probe_terminal_mr_stale", f"{PROBE_EVENT_PREFIX}_terminal_mr_stale"):
        subject = f"[CI终态] Item {item} {repo_ref} {PROBE_LABEL}已终态但MR仍假running"
        body_lines = [
            *header_lines,
            f"- **停滞阈值**: >= {entry.get('stale_minutes', DEFAULT_STALE_MINUTES)} 分钟无变化",
            "",
            f"### {PROBE_LABEL} 底层终态证据",
        ]
        for f in ((probe_result or {}).get("terminal_findings") or [])[:8]:
            parts = [f"`{f.get('check_name')}` → {PROBE_LABEL} `{f.get('status')}`"]
            if f.get("check_id"):
                parts.append(f"check_id=`{f['check_id']}`")
            if f.get("pipeline_run_id"):
                parts.append(f"pipeline_run_id=`{f['pipeline_run_id']}`")
            if f.get("job_run_id"):
                parts.append(f"job_run_id=`{f['job_run_id']}`")
            if f.get("fail_reason"):
                parts.append(f"fail_reason={f['fail_reason']}")
            if f.get("detail"):
                parts.append(f"detail={f['detail']}")
            if f.get("url"):
                parts.append(f"url={f['url']}")
            body_lines.append("- " + " · ".join(parts))
        body_lines.extend([
            "",
            f"{PROBE_LABEL} 底层任务已终态但 MR Check 状态未回写，本地监控已自动摘除，请介入核查。",
        ])
    elif event == "ci_watch_timeout":
        created_dt = parse_iso(entry.get("created_at"))
        elapsed_h = ((now - created_dt).total_seconds() / 3600.0) if created_dt else 0.0
        running_names = [
            str(x.get("name") or "")
            for x in ((analysis or {}).get("running_required") or [])
        ]
        pending_extra = [
            f"run:{rid}({v.get('state')}/{v.get('status')})"
            for rid, v in (extra_result or {}).items()
            if not (v.get("state") == "terminal" and v.get("passed"))
        ]
        pending_require = [
            f"require:{r.get('pattern')}({r.get('status')}:{','.join(str(x) for x in (r.get('matched') or [])[:2]) or 'none'})"
            for r in (require_results or [])
            if isinstance(r, dict) and not r.get("passed")
        ]
        pending_verify = [
            f"pipeline:{p.get('pipeline')}({p.get('run_id')}:{p.get('status')})"
            for p in ((verify_result or {}).get("runs") or [])
            if isinstance(p, dict) and p.get("state") in ("active", "unknown")
        ]
        if (verify_result or {}).get("state") == "error":
            pending_verify.append(f"verify_error({str((verify_result or {}).get('error') or '')[:120]})")
        probe_at_key, probe_summary_key = _probe_state_keys(entry.get("probe_state_prefix"))
        subject = f"[CI终态] Item {item} {repo_ref} 等待超时熔断"
        body_lines = [
            *header_lines,
            f"- **已等待时长**: {elapsed_h:.2f}h（上限 {entry.get('max_wait_hours', DEFAULT_MAX_WAIT_HOURS)}h）",
            f"- **仍未完成项**: {', '.join((running_names + pending_extra + pending_require + pending_verify)[:10]) or '(pending/no_checks)'}",
            f"- **最近 {PROBE_LABEL} 探针**: {entry.get('last_probe_summary') or entry.get(probe_summary_key) or '(none)'}",
            "",
            "已达最大等待熔断阈值，本地监控已自动摘除，请人工/Bot 介入升级排查。",
        ]
    else:  # observer_cli_error
        err_cnt = int(entry.get("consecutive_errors") or 0)
        subject = f"[CI观测异常] Item {item} {repo_ref} 连续{err_cnt}次{PROBE_LABEL}查询失败"
        body_lines = [
            *header_lines,
            f"- **连续失败次数**: {err_cnt}",
            f"- **最近错误**: `{error_detail or entry.get('last_error') or 'unknown'}`",
            "",
            "本地观察器保留该监控条目（fail-safe 未摘除），请检查 Provider CLI 登录态或网络连通性。",
        ]

    non_blocking_notes = [
        n for n in ((analysis or {}).get("non_blocking_notes") or []) if isinstance(n, dict)
    ]
    if non_blocking_notes:
        body_lines.extend(["", "### 非阻断提示（不触发撤单）"])
        for n in non_blocking_notes[:10]:
            body_lines.append(
                f"- `{n.get('name') or 'unknown'}` ({str(n.get('conclusion') or n.get('status') or 'unknown')}, required={n.get('required')})"
            )

    final_lines = [WAKE_NOTICE_FIRST_LINE, "", *body_lines]
    return subject, "\n".join(final_lines).strip() + "\n"


def evaluate_entry(
    entry: dict[str, Any],
    *,
    live: bool,
    now: dt.datetime,
    env: dict[str, str],
    provider: BaseProvider,
    cmd_runner: CmdRunner = run_cmd_default,
) -> dict[str, Any]:
    """Evaluate one watch entry. Returns mutation instructions + result summary."""
    orca_bin = get_orca_bin(env)
    repo = entry["repo"]
    mr = entry["mr"]
    sha = entry["sha"]
    key = entry["key"]
    now_iso = format_iso(now)

    updated = dict(entry)
    updated["last_polled_at"] = now_iso
    prev_streak = int(updated.get("consecutive_errors") or 0)
    prev_error_alerted = bool(updated.get("error_alerted"))

    def _handle_query_error(err_text: str, summary_prefix: str, *, streak: int, alerted: bool) -> dict[str, Any]:
        streak += 1
        updated["consecutive_errors"] = streak
        updated["last_error"] = err_text
        updated["last_status_summary"] = f"{summary_prefix}({streak})"
        updated["error_alerted"] = alerted
        alert_sent = False
        alert_subject = alert_body = None
        send_err = None
        if streak >= CONSECUTIVE_ERROR_ALERT_THRESHOLD and not alerted:
            alert_subject, alert_body = format_notification("observer_cli_error", updated, now=now, error_detail=err_text)
            if live:
                ok, detail = send_handoff(
                    orca_bin, updated["bot"], alert_subject, alert_body,
                    chat=updated.get("chat"), item=updated.get("item"), env=env, cmd_runner=cmd_runner,
                )
                alert_sent = ok
                if ok:
                    updated["error_alerted"] = True
                else:
                    send_err = detail
        return {
            "key": key,
            "event": "observer_cli_error" if streak >= CONSECUTIVE_ERROR_ALERT_THRESHOLD else "transient_cli_error",
            "remove": False,
            "woke_bot": alert_sent,
            "would_wake": alert_subject is not None,
            "subject": alert_subject,
            "body": alert_body,
            "updated_entry": updated,
            "error": send_err or err_text,
        }

    try:
        mr_data = provider.fetch_status(repo, mr, env=env, cmd_runner=cmd_runner)
    except Exception as exc:
        return _handle_query_error(str(exc)[:300], "provider_error", streak=prev_streak, alerted=prev_error_alerted)

    updated["consecutive_errors"] = 0
    updated["error_alerted"] = False
    updated["last_error"] = None

    analysis = analyze_status(mr_data)
    checks_raw = mr_data.get("checks") if isinstance(mr_data.get("checks"), list) else []
    extra_run_ids = [str(x) for x in (updated.get("extra_runs") or []) if str(x).strip()]
    require_patterns = [str(x) for x in (updated.get("require_checks") or []) if str(x).strip()]
    notes_names = [
        str(n.get("name") or "unknown")
        for n in analysis["non_blocking_notes"]
        if isinstance(n, dict)
    ]

    def _watch_suffix(
        extra_statuses: dict[str, dict[str, Any]],
        require_results: list[dict[str, Any]],
        verify_result: dict[str, Any] | None = None,
    ) -> str:
        parts: list[str] = []
        if extra_statuses:
            parts.append(
                "extra[" + ",".join(
                    f"{rid}:{v.get('state')}/{v.get('status')}"
                    for rid, v in extra_statuses.items()
                ) + "]"
            )
        if require_results:
            parts.append(
                "require[" + ",".join(
                    f"{r.get('pattern')}:{r.get('status')}" for r in require_results
                ) + "]"
            )
        if verify_result and verify_result.get("state") == "active":
            active_runs = [
                f"{p.get('pipeline')}:{p.get('run_id')}:{p.get('status')}"
                + (f"({p.get('detail')})" if p.get("detail") else "")
                for p in (verify_result.get("runs") or [])
                if isinstance(p, dict) and p.get("state") in ("active", "unknown")
            ]
            parts.append("pipeline[" + (",".join(active_runs[:4]) or "active") + "]")
        if notes_names:
            notes_preview = []
            for n in analysis["non_blocking_notes"][:4]:
                notes_preview.append(f"{n.get('name') or 'unknown'}:{n.get('conclusion') or n.get('status') or 'unknown'}")
            parts.append("nonblocking[" + ",".join(notes_preview) + "]")
        return (" " + " ".join(parts)) if parts else ""

    def _wake_and_remove(
        event: str,
        *,
        failed_details: list[dict[str, Any]] | None = None,
        probe_result: dict[str, Any] | None = None,
        extra_result: dict[str, dict[str, Any]] | None = None,
        require_results: list[dict[str, Any]] | None = None,
        verify_result: dict[str, Any] | None = None,
        cause: str | None = None,
    ) -> dict[str, Any]:
        subject, body = format_notification(
            event,
            updated,
            now=now,
            analysis=analysis,
            failed_details=failed_details,
            probe_result=probe_result,
            extra_result=extra_result,
            require_results=require_results,
            verify_result=verify_result,
        )
        woke = False
        send_err = None
        should_remove = True
        if live:
            ok, detail = send_handoff(
                orca_bin,
                updated["bot"],
                subject,
                body,
                chat=updated.get("chat"),
                item=updated.get("item"),
                env=env,
                cmd_runner=cmd_runner,
            )
            woke = ok
            if not ok:
                should_remove = False
                send_err = f"send_handoff failed: {detail}"
                updated["last_error"] = send_err
        updated["last_status_summary"] = event
        cause_val = cause or {
            "mr_closed_or_merged": "merged" if analysis["mr_status"] == "merged" else "closed",
            "head_sha_changed": "head_sha_changed",
            "conflict_detected": "conflict",
            "ci_watch_timeout": "timeout",
            "ci_failed": "mr_checks",
            "ci_passed_ready": "mr_checks",
        }.get(event, "probe" if event.endswith("_terminal_mr_stale") else event)
        extra_sig = ",".join(
            f"{rid}:{v.get('state')}:{v.get('status')}:{'passed' if v.get('passed') else 'failed' if v.get('failed') else 'unknown'}"
            for rid, v in sorted((extra_result or {}).items())
        ) or "none"
        return {
            "key": key,
            "event": event,
            "remove": should_remove,
            "woke_bot": woke,
            "would_wake": True,
            "subject": subject,
            "body": body,
            "updated_entry": updated,
            "error": send_err,
            "non_blocking": notes_names,
            "sha": analysis.get("head_sha") or sha,
            "cause": cause_val,
            "run_sig": analysis.get("fingerprint") or "",
            "extra_runs": extra_sig,
        }

    if analysis["mr_status"] in CLOSED_MR_STATUSES:
        return _wake_and_remove("mr_closed_or_merged")

    if analysis["head_sha"] and not shas_match(analysis["head_sha"], sha):
        return _wake_and_remove("head_sha_changed")

    if analysis["conflict"] is True:
        return _wake_and_remove("conflict_detected")

    extra_pipeline_cache = updated.get("extra_run_pipelines")
    if not isinstance(extra_pipeline_cache, dict):
        extra_pipeline_cache = {}
    else:
        extra_pipeline_cache = dict(extra_pipeline_cache)
    extra_run_file_map = updated.get("extra_run_files")
    if not isinstance(extra_run_file_map, dict):
        extra_run_file_map = {}
    else:
        extra_run_file_map = {
            str(k): str(v).strip()
            for k, v in extra_run_file_map.items()
            if str(k).strip() and str(v or "").strip()
        }
    extra_statuses = evaluate_extra_runs(
        provider,
        repo,
        mr,
        extra_run_ids,
        branch=analysis["source_branch"],
        checks=checks_raw,
        watched_sha=sha,
        env=env,
        cmd_runner=cmd_runner,
        pipeline_cache=extra_pipeline_cache,
        extra_run_files=extra_run_file_map,
    ) if extra_run_ids else {}
    if extra_run_ids:
        updated["extra_run_pipelines"] = extra_pipeline_cache
        updated["extra_run_files"] = extra_run_file_map
    require_results = evaluate_require_checks(require_patterns, checks_raw) if require_patterns else []

    extra_query_errors = [
        (rid, v) for rid, v in extra_statuses.items() if v.get("query_error")
    ]
    if extra_query_errors:
        err_text = "; ".join(
            f"extra run {rid}: {v.get('detail') or v.get('status')}"
            for rid, v in extra_query_errors
        )[:300]
        return _handle_query_error(err_text, "extra_query_error", streak=prev_streak, alerted=prev_error_alerted)

    extra_failed = [
        v for v in extra_statuses.values()
        if v.get("state") == "terminal" and v.get("failed")
    ]
    extra_active = [v for v in extra_statuses.values() if v.get("state") == "active"]
    extra_all_passed = all(
        v.get("state") == "terminal" and v.get("passed") for v in extra_statuses.values()
    )
    require_failed = [r for r in require_results if r.get("status") == "failed"]
    require_running = [r for r in require_results if r.get("status") == "running"]
    require_all_passed = all(r.get("passed") for r in require_results)
    blocking_failed = (
        bool(analysis["failed_required"])
        or bool(extra_failed)
        or bool(require_failed)
    )
    has_running = (
        bool(analysis["running_required"])
        or bool(extra_active)
        or bool(require_running)
    )
    blocking_wait = blocking_failed and (has_running or analysis["merge_checks_pending"])

    if blocking_failed and not blocking_wait:
        failed_details = enrich_failed_checks(
            provider,
            repo,
            mr,
            analysis["failed_required"],
            sha,
            env=env,
            cmd_runner=cmd_runner,
        )
        if analysis["failed_required"]:
            failure_cause = "mr_checks"
        elif extra_failed:
            failure_cause = "extra_run"
        elif require_failed:
            failure_cause = "required_check"
        else:
            failure_cause = "mr_checks"
        return _wake_and_remove(
            "ci_failed",
            failed_details=failed_details,
            extra_result=extra_statuses,
            require_results=require_results,
            cause=failure_cause,
        )

    verify_result: dict[str, Any] | None = None
    if (
        not analysis["running_required"]
        and not analysis["unknown_required"]
        and len(analysis["passed_required"]) > 0
        and not analysis["truncated"]
        and analysis["no_conflict_ok"]
        and not analysis["merge_checks_pending"]
        and not extra_active
        and ((not extra_run_ids) or extra_all_passed)
        and require_all_passed
    ):
        verify_result = provider.verify_ready_runs(
            repo, mr, branch=analysis["source_branch"], watched_sha=analysis.get("head_sha") or sha,
            analysis={**analysis, "require_checks": require_patterns, "extra_runs": extra_run_ids},
            extra_statuses=extra_statuses, env=env, cmd_runner=cmd_runner,
        )
        vstate = (verify_result or {}).get("state")
        if vstate == "failed":
            return _wake_and_remove(
                "ci_failed", extra_result=extra_statuses, require_results=require_results,
                verify_result=verify_result, cause="pipeline_runs",
            )
        if vstate in (None, "passed", "none"):
            return _wake_and_remove(
                "ci_passed_ready", extra_result=extra_statuses,
                require_results=require_results, verify_result=verify_result,
            )
        if vstate != "active":
            verify_result = {"state": "error", "error": str((verify_result or {}).get("error") or f"invalid verify_ready_runs state={vstate!r}")}

    verify_active = verify_result is not None and verify_result.get("state") == "active"
    verify_error = verify_result is not None and verify_result.get("state") == "error"
    created_dt = parse_iso(updated.get("created_at")) or now
    last_change_dt = parse_iso(updated.get("last_change_at")) or created_dt
    prev_fp = updated.get("last_fingerprint")
    curr_fp = analysis["fingerprint"]
    if not verify_error and (extra_statuses or require_results or verify_active):
        extra_fp_payload = {
            "base": curr_fp,
            "extra": {
                rid: [v.get("state"), v.get("status"), bool(v.get("passed")), bool(v.get("failed")), str(v.get("detail") or "")]
                for rid, v in sorted(extra_statuses.items())
            },
            "require": [
                [r.get("pattern"), r.get("status"), bool(r.get("passed"))]
                for r in require_results
            ],
        }
        if verify_active:
            extra_fp_payload["verify"] = {
                "state": "active",
                "runs": [
                    [p.get("pipeline"), p.get("run_id"), p.get("run_seq"), p.get("state"), p.get("status"), p.get("detail")]
                    for p in (verify_result.get("runs") or [])
                    if isinstance(p, dict) and p.get("state") in ("active", "unknown")
                ],
            }
        curr_fp = hashlib.sha256(
            json.dumps(extra_fp_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]

    if not verify_error:
        if prev_fp is None:
            updated["last_fingerprint"] = curr_fp
        elif prev_fp != curr_fp:
            updated["last_fingerprint"] = curr_fp
            updated["last_change_at"] = now_iso
            last_change_dt = now

    max_wait_hours = float(updated.get("max_wait_hours") or DEFAULT_MAX_WAIT_HOURS)
    stale_minutes = float(updated.get("stale_minutes") or DEFAULT_STALE_MINUTES)
    total_wait_min = (now - created_dt).total_seconds() / 60.0
    stale_elapsed_min = (now - last_change_dt).total_seconds() / 60.0
    suffix = _watch_suffix(extra_statuses, require_results, verify_result)

    if total_wait_min >= max_wait_hours * 60.0:
        return _wake_and_remove(
            "ci_watch_timeout",
            extra_result=extra_statuses,
            require_results=require_results,
            verify_result=verify_result,
        )

    if verify_error:
        err_text = str(verify_result.get("error") or "ready run verification failed")[:300]
        return _handle_query_error(err_text, "ready_runs_error", streak=prev_streak, alerted=prev_error_alerted)

    if blocking_wait:
        updated["last_status_summary"] = (
            f"blocking_failed_waiting_running(passed={len(analysis['passed_required'])},"
            f"running={len(analysis['running_required'])},extra_active={len(extra_active)},"
            f"stale={stale_elapsed_min:.1f}m){suffix}"
        )
        return {
            "key": key,
            "event": "running_quiet",
            "remove": False,
            "woke_bot": False,
            "would_wake": False,
            "subject": None,
            "body": None,
            "updated_entry": updated,
            "error": None,
            "non_blocking": notes_names,
        }

    if verify_active or stale_elapsed_min < stale_minutes:
        updated["last_status_summary"] = (
            f"running(passed={len(analysis['passed_required'])},"
            f"running={len(analysis['running_required'])},"
            f"stale={stale_elapsed_min:.1f}m){suffix}"
        )
        return {
            "key": key,
            "event": "running_quiet",
            "remove": False,
            "woke_bot": False,
            "would_wake": False,
            "subject": None,
            "body": None,
            "updated_entry": updated,
            "error": None,
            "non_blocking": notes_names,
        }

    probe_candidates = analysis["running_required"] + analysis["unknown_required"]
    if not probe_candidates and extra_active:
        probe_result = {
            "verdict": "active", "terminal_findings": [], "unknown_findings": [],
            "active_findings": [
                {"source": "extra-run", "run_id": v.get("run_id"), "pipeline": v.get("pipeline"), "status": v.get("status"), "detail": v.get("detail"), "url": v.get("url")}
                for v in extra_active
            ],
            "summary": "; ".join(
                f"{v.get('pipeline') or v.get('run_id') or 'unknown'}={v.get('status') or 'unknown'}"
                for v in extra_active[:4]
            ),
        }
    else:
        probe_result = probe_checks(
            provider, repo, mr, analysis["source_branch"], sha, probe_candidates, env=env, cmd_runner=cmd_runner,
        )
    probe_summary_text = f"{probe_result['verdict']}: {probe_result['summary']}"
    probe_at_key, probe_summary_key = _probe_state_keys()
    updated["last_probe_check_at"] = now_iso
    updated["last_probe_summary"] = probe_summary_text
    updated[probe_at_key] = now_iso
    updated[probe_summary_key] = probe_summary_text

    if probe_result["verdict"] == "terminal":
        return _wake_and_remove(
            f"{PROBE_EVENT_PREFIX}_terminal_mr_stale",
            probe_result=probe_result,
            extra_result=extra_statuses,
            require_results=require_results,
        )

    updated["last_status_summary"] = (
        f"stale_{PROBE_EVENT_PREFIX}_{probe_result['verdict']}(stale={stale_elapsed_min:.1f}m,"
        f"wait={total_wait_min / 60.0:.2f}h){suffix}"
    )
    return {
        "key": key,
        "event": f"{PROBE_EVENT_PREFIX}_{probe_result['verdict']}_quiet",
        "remove": False,
        "woke_bot": False,
        "would_wake": False,
        "subject": None,
        "body": None,
        "updated_entry": updated,
        "error": None,
        "non_blocking": notes_names,
    }


def poll_watches(
    *,
    state_file: str,
    live: bool,
    now: dt.datetime | None = None,
    env: dict[str, str] | None = None,
    provider: BaseProvider | None = None,
    cmd_runner: CmdRunner = run_cmd_default,
) -> dict[str, Any]:
    run_env = env if env is not None else build_cron_env(strip_session_id=True)
    provider_obj = provider if provider is not None else build_provider(None, None)
    now_dt = now if now is not None else utc_now()
    now_cst_str = now_dt.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")

    snapshot = load_state(state_file)
    entries = list(snapshot["watches"].values())
    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("key") or "")))

    results: list[dict[str, Any]] = []
    for entry in entries:
        res = evaluate_entry(
            entry,
            live=live,
            now=now_dt,
            env=run_env,
            provider=provider_obj,
            cmd_runner=cmd_runner,
        )
        results.append(res)

    if live and results:
        def _commit(cur_state: dict[str, Any]) -> None:
            watches = cur_state["watches"]
            for res in results:
                key = res["key"]
                orig_sha = res["updated_entry"]["sha"]
                cur_entry = watches.get(key)
                if cur_entry is None:
                    continue
                if cur_entry.get("sha") != orig_sha:
                    continue
                if res["remove"]:
                    watches.pop(key, None)
                else:
                    watches[key] = res["updated_entry"]

        mutate_state(state_file, _commit)

    woke_count = sum(1 for r in results if r["woke_bot"])
    would_wake_count = sum(1 for r in results if r["would_wake"])
    removed_count = sum(1 for r in results if r["remove"])
    error_count = sum(1 for r in results if r["error"])

    return {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "timestamp": now_cst_str,
        "state_file": state_file,
        "checked": len(results),
        "woke": woke_count,
        "would_wake": would_wake_count,
        "removed": removed_count,
        "errors": error_count,
        "results": [
            {
                "key": r["key"],
                "event": r["event"],
                "remove": r["remove"],
                "woke_bot": r["woke_bot"],
                "would_wake": r["would_wake"],
                "subject": r["subject"],
                "error": r["error"],
                "summary": r["updated_entry"].get("last_status_summary"),
                "sha": r.get("sha", ""),
                "cause": r.get("cause", ""),
                "run_sig": r.get("run_sig", ""),
                "extra_runs": r.get("extra_runs", ""),
            }
            for r in results
        ],
    }


def format_poll_log(summary: dict[str, Any]) -> str:
    lines = [
        f"[{summary['timestamp']}] [ci_watch] mode={summary['mode']} "
        f"checked={summary['checked']} woke={summary['woke']} "
        f"would_wake={summary['would_wake']} removed={summary['removed']} "
        f"errors={summary['errors']}"
    ]
    for r in summary.get("results") or []:
        parts = [f"  - {r['key']}: event={r['event']} summary={r['summary']}"]
        if r.get("woke_bot"):
            parts.append("woke=true")
        elif r.get("would_wake"):
            parts.append("would_wake=true")
        if r.get("remove"):
            parts.append("remove=true")
            for field in ("sha", "cause", "run_sig", "extra_runs"):
                if r.get(field):
                    parts.append(f"{field}={r[field]}")
        if r.get("error"):
            parts.append(f"error={r['error']}")
        lines.append(" ".join(parts))
    return "\n".join(lines) + "\n"


def write_log_if_needed(text: str, log_file: str) -> None:
    _ensure_parent_dir(log_file, mode=0o700)
    try:
        stdout_stat = os.fstat(sys.stdout.fileno())
        if os.path.exists(log_file):
            log_stat = os.stat(log_file)
            if (stdout_stat.st_dev, stdout_stat.st_ino) == (log_stat.st_dev, log_stat.st_ino):
                return
    except Exception:
        pass
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(text)


def format_watch_table(watches: list[dict[str, Any]]) -> str:
    if not watches:
        return "(no active CI watches)\n"
    lines = [
        "KEY | ITEM | BOT | SHA | MAX_H | STALE_M | STATUS | LAST_POLLED",
        "-" * 96,
    ]
    for w in watches:
        lines.append(
            f"{w.get('key')} | #{w.get('item')} | {w.get('bot')} | "
            f"{str(w.get('sha') or '')[:10]} | {w.get('max_wait_hours')} | "
            f"{w.get('stale_minutes')} | {w.get('last_status_summary')} | "
            f"{w.get('last_polled_at') or '-'}"
        )
    return "\n".join(lines) + "\n"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ci_watch.py",
        description="Generic 0-Token CI / MR observer with pluggable providers.",
    )
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="State JSON path")
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE, help="Poll flock path")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE, help="Poll log file path")
    parser.add_argument(
        "--provider",
        default=None,
        help="CI provider: github (default) or cli (overrides config provider)",
    )
    parser.add_argument(
        "--provider-config",
        default=None,
        help="Provider JSON config path (or inline JSON); defaults to CI_WATCH_PROVIDER_CONFIG",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Register or overwrite a CI watch for (repo, mr)")
    p_add.add_argument("--repo", required=True, help="Repository path, e.g. owner/repo")
    p_add.add_argument("--mr", required=True, help="Merge request / pull request number")
    p_add.add_argument("--sha", required=True, help="Commit SHA to watch")
    p_add.add_argument("--item", required=True, type=int, help="Orca Item number")
    p_add.add_argument("--bot", required=True, help="Target Bot name")
    p_add.add_argument("--max-wait-hours", type=float, default=DEFAULT_MAX_WAIT_HOURS)
    p_add.add_argument("--stale-minutes", type=float, default=DEFAULT_STALE_MINUTES)
    extra_run_flags = ["--extra-run"]
    raw_aliases = _CFG.get("extra_run_aliases") or _CFG.get("extra_run_alias") or []
    if isinstance(raw_aliases, str):
        raw_aliases = [raw_aliases]
    for alias in raw_aliases if isinstance(raw_aliases, list) else []:
        text = str(alias or "").strip()
        if text.startswith("--") and text not in extra_run_flags:
            extra_run_flags.append(text)
    p_add.add_argument(
        *extra_run_flags,
        dest="extra_runs",
        action="append",
        default=[],
        help="Optional external pipeline run id bound to this watch (repeatable)",
    )
    p_add.add_argument(
        "--extra-run-file",
        dest="extra_run_files",
        action="append",
        default=[],
        help="Optional <run_id>=<file> pipeline YAML binding for an extra run (repeatable)",
    )
    p_add.add_argument(
        "--require-check",
        dest="require_checks",
        action="append",
        default=[],
        help="Optional check-name pattern that must appear and pass before ready (repeatable)",
    )
    p_add.add_argument(
        "--chat",
        default=None,
        help="Optional wake-up chat/session id (bare or orca_session_id:<id>, must be an open chat of --bot); defaults to active item chat or Home Chat (never creates a new chat)",
    )
    p_add.add_argument("--json", action="store_true", dest="as_json")

    p_rm = sub.add_parser("remove", help="Remove a CI watch for (repo, mr)")
    p_rm.add_argument("--repo", required=True)
    p_rm.add_argument("--mr", required=True)
    p_rm.add_argument("--json", action="store_true", dest="as_json")

    p_ls = sub.add_parser("list", help="List active CI watches")
    p_ls.add_argument("--json", action="store_true", dest="as_json")

    p_poll = sub.add_parser("poll", help="Poll all active CI watches")
    mode = p_poll.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode.add_argument("--live", action="store_true", help="Update state and send wake-ups")
    p_poll.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _log_ledger_err(msg: str, log_file: str | None) -> None:
    sys.stderr.write(msg)
    if not log_file:
        return
    try:
        err_st = os.fstat(sys.stderr.fileno())
        if os.path.exists(log_file):
            log_st = os.stat(log_file)
            if (err_st.st_dev, err_st.st_ino) == (log_st.st_dev, log_st.st_ino):
                return
    except Exception:
        pass
    try:
        _ensure_parent_dir(log_file, mode=0o700)
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(msg)
    except Exception:
        pass


def _run_ledger_cmd(name: str, args: list[str], timeout_s: int, env: dict[str, str], log_file: str | None) -> None:
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if not os.path.exists(script):
        return
    tag = name[:-3] if name.endswith(".py") else name
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [sys.executable, script, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        out, err_txt = proc.communicate(timeout=timeout_s)
        if proc.returncode != 0:
            now_str = utc_now().astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
            detail = (err_txt or out).strip()[:200]
            _log_ledger_err(f"[{now_str}] [{tag}] sync failed rc={proc.returncode}: {detail}\n", log_file)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
        now_str = utc_now().astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
        _log_ledger_err(f"[{now_str}] [{tag}] sync timeout after {timeout_s}s (process group killed)\n", log_file)
    except Exception as exc:
        now_str = utc_now().astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
        _log_ledger_err(f"[{now_str}] [{tag}] sync error: {type(exc).__name__}: {exc}\n", log_file)


def _sync_ci_results_to_work_ledger(summary: dict[str, Any] | None, env: dict[str, str], local_state: str | None = None) -> list:
    results: list = []
    try:
        wl_db = wlc.resolve_db_path(env, local_state=local_state, default_local=DEFAULT_STATE_FILE)
        if not wl_db or not os.path.isfile(wl_db):
            return results
        targets: list[tuple[str, int, str, str]] = []
        for r in ((summary or {}).get("results") or []):
            if not isinstance(r, dict):
                continue
            ev = str(r.get("event") or "")
            ci = "red" if ev == "ci_failed" else ("green" if ev == "ci_passed_ready" else "")
            if not ci:
                continue
            key = str(r.get("key") or "")
            if "#" not in key:
                continue
            repo, _, num = key.rpartition("#")
            try:
                iid = int(num)
            except Exception:
                continue
            targets.append((repo, iid, ci, ev))
        if not targets:
            return results
        wl = wlc.load_work_ledger(os.path.dirname(os.path.abspath(__file__)))
        if wl is None:
            raise RuntimeError("work_ledger_unavailable")
        conn = wl.connect(wl_db, writable=True)
        try:
            for repo, iid, ci, ev in targets:
                res = wl.record_ci_sync(conn, repo=repo, iid=iid, ci_summary=ci, status=ev, source_channel="c3")
                results.append({"outcome": res, "repo": repo, "iid": iid, "ci": ci, "event": ev})
                wlc.emit_telemetry("ci_watch", "work_ledger_ci_sync", "ok" if res.get("recorded") else "error",
                                   res.get("reason") or "", env=env, repo=repo, iid=iid, ci=ci)
        finally:
            conn.close()
    except Exception as exc:
        wlc.emit_telemetry("ci_watch", "work_ledger_ci_sync", "error", type(exc).__name__ + ":" + str(exc)[:160], env=env)
    return results


def _ingest_orca_quick(env: dict[str, str], log_file: str | None, local_state: str | None = None) -> None:
    try:
        wl_db = wlc.resolve_db_path(env, local_state=local_state, default_local=DEFAULT_STATE_FILE)
        if not wl_db or not os.path.isfile(wl_db):
            return
        res = wlc.run_quick_ingest(wl_db, env=env, script_dir=os.path.dirname(os.path.abspath(__file__)), timeout=20, log_file=log_file)
        wlc.emit_telemetry("ci_watch", "ingest_orca_quick", "ok" if res.get("ok") else "error",
                           res.get("reason") or "", env=env, rc=res.get("rc"), timeout=res.get("timeout"))
    except Exception as exc:
        wlc.emit_telemetry("ci_watch", "ingest_orca_quick", "error", type(exc).__name__ + ":" + str(exc)[:160], env=env)


def _trigger_mr_ledger_sync(env: dict[str, str], log_file: str | None, summary: dict[str, Any] | None = None,
                            local_state: str | None = None) -> None:
    _sync_ci_results_to_work_ledger(summary, env, local_state)
    _ingest_orca_quick(env, log_file, local_state)
    if os.environ.get("ORCA_CI_WATCH_SKIP_LEDGER") == "1":
        return
    _run_ledger_cmd("mr_ledger.py", ["sync", "--incremental"], 90, env, log_file)
    _run_ledger_cmd("improvement_ledger.py", ["sync"], 15, env, log_file)


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "add":
        try:
            res = add_watch(
                args.state_file,
                repo=args.repo,
                mr=args.mr,
                sha=args.sha,
                item=args.item,
                bot=args.bot,
                max_wait_hours=args.max_wait_hours,
                stale_minutes=args.stale_minutes,
                extra_runs=args.extra_runs,
                extra_run_files=args.extra_run_files,
                require_checks=args.require_checks,
                chat=args.chat,
            )
        except ValueError as exc:
            sys.stderr.write(f"ci_watch.py: error: {exc}\n")
            return 2
        if args.as_json:
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        else:
            e = res["entry"]
            extra = f" (replaced sha={res['replaced_sha'][:10]})" if res.get("replaced_sha") else ""
            sys.stdout.write(
                f"{res['action']}: {e['key']} sha={e['sha'][:10]} item=#{e['item']} "
                f"bot={e['bot']} max_wait={e['max_wait_hours']}h stale={e['stale_minutes']}m{extra}\n"
            )
        return 0

    if args.command == "remove":
        res = remove_watch(args.state_file, repo=args.repo, mr=args.mr)
        if args.as_json:
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(f"removed={res['removed']}: {res['key']}\n")
        return 0

    if args.command == "list":
        watches = list_watches(args.state_file)
        if args.as_json:
            sys.stdout.write(
                json.dumps({"ok": True, "count": len(watches), "watches": watches}, ensure_ascii=False, indent=2)
                + "\n"
            )
        else:
            sys.stdout.write(format_watch_table(watches))
        return 0

    if args.command == "poll":
        live = bool(args.live)
        env = build_cron_env(strip_session_id=True)
        provider = build_provider(args.provider, args.provider_config)
        os.makedirs(os.path.dirname(os.path.abspath(args.lock_file)) or "/tmp", exist_ok=True)
        with open(args.lock_file, "a+", encoding="utf-8") as lock_fp:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                now_str = utc_now().astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
                msg = f"[{now_str}] [ci_watch] skipped: another instance holds {args.lock_file}\n"
                if args.as_json:
                    sys.stdout.write(
                        json.dumps({"ok": True, "skipped": True, "reason": "lock_held", "lock_file": args.lock_file})
                        + "\n"
                    )
                else:
                    sys.stdout.write(msg)
                if live:
                    write_log_if_needed(msg, args.log_file)
                return 0

            try:
                summary = poll_watches(
                    state_file=args.state_file,
                    live=live,
                    env=env,
                    provider=provider,
                )
                log_text = format_poll_log(summary)
                if args.as_json:
                    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
                else:
                    sys.stdout.write(log_text)
                if live:
                    write_log_if_needed(log_text, args.log_file)
            finally:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        if live:
            _trigger_mr_ledger_sync(env=env, log_file=args.log_file, summary=summary, local_state=args.state_file)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
