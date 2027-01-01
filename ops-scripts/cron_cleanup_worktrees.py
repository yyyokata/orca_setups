#!/usr/bin/env python3
"""Zero-token local workspace / Git worktree cleanup cron (dry-run by default).

With --live (never --force): removes idle clean Orca Git worktrees (review TTL 2h, completed 6h,
general 24h), completed clean worktrees after completed_grace_hours.worktree (6h default), redundant
host `::workspace:` metadata (24h), prunable native worktree metadata, clean external native
worktrees under allowed parent dirs and non-Orca chat-scratch detached snapshots (2h default), and
hides /tmp|chat-scratch zombie repos plus duplicate linked-worktree repo registrations. Never
force-removes dirty or active/linked worktrees; named-branch removal preserves the local branch and
any unpushed commits. Fail-safe: any orca CLI error or malformed JSON aborts before any cleanup (exit 1).
"""
from __future__ import annotations
import argparse
import datetime as dt
import fcntl
import glob
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter

if "--profile" in sys.argv and sys.argv.index("--profile") + 1 < len(sys.argv):
    _pi = sys.argv.index("--profile"); os.environ["ORCA_LOCAL_PROFILE"] = sys.argv[_pi + 1]; del sys.argv[_pi:_pi + 2]


def _load_local_profile():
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
_WC_CFG = {}
if isinstance(_PROFILE.get("worktree_cleanup"), dict):
    _WC_CFG = _PROFILE["worktree_cleanup"]


def _real(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def _under(path, root):
    p, r = _real(path), _real(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.path.abspath(os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca")))
UTILITY_BOT_DIR = os.environ.get("ORCA_UTILITY_BOT_DIR") or str(
    _PROFILE.get("utility_bot_dir") or os.path.join(ORCA_ROOT, "bots", "utility")
)
WORKSPACE_ROOT = os.path.abspath(os.environ.get("WORKSPACE_ROOT") or os.path.join(HOME, "Workspace"))
WORKSPACE_TMP_ROOT = _real(os.environ.get("ORCA_WORKSPACE_TMP_ROOT") or os.path.join(WORKSPACE_ROOT, ".tmp"))
WORKSPACE_TMP_PARTITIONS = (
    ("isolated-repos", "ttl", 24.0),
    ("review-packs", "ttl", 24.0),
    ("static-env", "pinned", None),
    ("artifacts", "ttl", 72.0),
)
WORKSPACE_TMP_TTL_PARTITIONS = tuple((name, ttl) for name, policy, ttl in WORKSPACE_TMP_PARTITIONS if policy == "ttl")
WORKSPACE_TMP_PARTITION_ROOTS = tuple(os.path.join(WORKSPACE_TMP_ROOT, name) for name, _, _ in WORKSPACE_TMP_PARTITIONS)
STATIC_ENV_ROOT = os.path.join(WORKSPACE_TMP_ROOT, "static-env")
CHAT_SCRATCH = os.path.realpath(os.path.join(ORCA_ROOT, "chat-scratch"))
BOTS_DIR = os.path.realpath(os.path.join(ORCA_ROOT, "bots"))
MR_LEDGER_DB = os.path.abspath(os.path.expanduser(str(_WC_CFG.get("mr_ledger_db") or os.path.join(ORCA_ROOT, "state", "mr_item_ledger.sqlite"))))
_DEFAULT_REPO_ALIASES = {
    "torch": "org-a/torch",
    "project-a": "org-a/project-a",
    "skills": "org-a/shared-skills",
    "orca_setups": "orca_setups",
}
REPO_ALIASES = dict(_DEFAULT_REPO_ALIASES)
REPO_ALIASES.update({
    str(k).strip().lower(): str(v).strip()
    for k, v in (_WC_CFG.get("repo_aliases") or {}).items()
    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
})
_DEFAULT_ARTIFACT_GLOBS = [
    {"glob": os.path.join(ORCA_ROOT, "review-artifacts", "*", "*")},
    {"glob": os.path.join(WORKSPACE_ROOT, "framework", "*-evidence*"), "repo_alias": "torch"},
    {"glob": os.path.join(WORKSPACE_ROOT, "project-a", "*-evidence*"), "repo_alias": "project-a"},
    {"glob": os.path.join(WORKSPACE_ROOT, "skills", "*-evidence*"), "repo_alias": "skills"},
    {"glob": os.path.join(WORKSPACE_ROOT, "environment", "*-evidence*"), "repo_alias": "orca_setups"},
    {"glob": os.path.join(WORKSPACE_ROOT, "torch", "*-evidence*"), "repo_alias": "torch"},
    {"glob": os.path.join(WORKSPACE_ROOT, "torch", "*-report*"), "repo_alias": "torch"},
    {"glob": os.path.join(WORKSPACE_ROOT, "project-a-mr90-consolidated", "*-evidence*"), "repo_alias": "project-a"},
    {"glob": os.path.join(WORKSPACE_ROOT, "project-a-mr90-consolidated", "*-report*"), "repo_alias": "project-a"},
    {"glob": os.path.join(WORKSPACE_ROOT, "shared-skills", "*-evidence*"), "repo_alias": "skills"},
    {"glob": os.path.join(WORKSPACE_ROOT, "shared-skills", "*-report*"), "repo_alias": "skills"},
    {"glob": os.path.join(CHAT_SCRATCH, "*", "*-evidence*")},
    {"glob": os.path.join(CHAT_SCRATCH, "*", "*-facts*")},
]
ARTIFACT_GLOBS = []
for _spec in _DEFAULT_ARTIFACT_GLOBS + [g for g in (_WC_CFG.get("artifact_globs") or []) if isinstance(g, dict) and str(g.get("glob") or "").strip()]:
    _key = (str(_spec.get("glob") or ""), str(_spec.get("repo_alias") or ""))
    if _key not in {(str(x.get("glob") or ""), str(x.get("repo_alias") or "")) for x in ARTIFACT_GLOBS}:
        ARTIFACT_GLOBS.append(_spec)
_GRACE_CFG = {}
if isinstance(_WC_CFG.get("completed_grace_hours"), dict):
    _GRACE_CFG = _WC_CFG["completed_grace_hours"]
_MRS, _ITEMS, _WORKTREE_PATHS, _LOCKED_WT_PATHS = {}, {}, set(), set()
_COMPLETION_LEDGER_OK = True
try: GRACE_ARTIFACT_H, GRACE_WORKTREE_H = max(0.0, float(_GRACE_CFG.get("artifact", 24.0))), max(0.0, float(_GRACE_CFG.get("worktree", 6.0)))
except (TypeError, ValueError): GRACE_ARTIFACT_H, GRACE_WORKTREE_H = 24.0, 6.0

DEFAULT_MAIN_REPOS = (
    "framework/torch",
    "project-a/project-a",
    "skills/shared-skills",
    "environment/orca_setups",
)
DEFAULT_PERMANENT_ROOTS = (
    "framework/torch",
    "framework/libtorch",
    "framework/erdos",
    "project-a/project-a",
    "project-a/artifacts",
    "skills/shared-skills",
    "environment/orca_setups",
    "environment/orca-chat-bridge",
    "environment/orca-session-relay",
)


def _configured_paths(key, env_key, defaults=()):
    raw = os.environ.get(env_key)
    if raw is not None:
        parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
    else:
        parts = [str(p).strip() for p in (_WC_CFG.get(key) or []) if isinstance(p, str) and p.strip()]
    resolved = []
    for part in list(defaults) + parts:
        part = os.path.expanduser(str(part))
        resolved.append(os.path.abspath(part if os.path.isabs(part) else os.path.join(WORKSPACE_ROOT, part)))
    return list(dict.fromkeys(resolved))


MAIN_REPOS = _configured_paths("main_repos", "ORCA_WORKTREE_MAIN_REPOS", DEFAULT_MAIN_REPOS)
PERMANENT_ROOTS = list(dict.fromkeys(
    MAIN_REPOS + _configured_paths("permanent_roots", "ORCA_WORKTREE_PERMANENT_ROOTS", DEFAULT_PERMANENT_ROOTS)
))
DEFAULT_LOG_FILE = str(
    _WC_CFG.get("log_file") or os.path.join(UTILITY_BOT_DIR, "memory", "archive", "cron-cleanup-worktrees.log")
)
DEFAULT_STATE_FILE = str(
    _WC_CFG.get("state_file") or os.path.join(ORCA_ROOT, "state", "cron-cleanup-worktrees-state.json")
)
DEFAULT_LOCK_FILE = "/tmp/orca-cron-cleanup-worktrees.lock"
LINK_FIELDS = (
    "linkedItems",
    "linkedIssue",
    "linkedPR",
    "linkedLinearIssue",
    "linkedGitLabMR",
    "linkedGitLabIssue",
    "linkedWorkItem",
    "linkedBitbucketPR",
    "linkedAzureDevOpsPR",
    "linkedGiteaPR",
)
WORKTREE_META_FILENAME = ".orca-worktree-meta.json"
WORKTREE_META_PURPOSES = frozenset({"review", "development"})
REVIEW_DISPATCH_ACTIONS = frozenset({"A1", "A3", "A4"})
DEVELOPMENT_DISPATCH_ACTIONS = frozenset({"A2"})
ORCHESTRATION_DB_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("ORCA_ORCHESTRATION_DB") or str(_WC_CFG.get("orchestration_db") or os.path.join(ORCA_ROOT, "orchestration.db"))
))
ACTION_KEYS = ("action1_git_worktree", "action2_workspace_metadata", "action3a_prune", "action3b_scratch_worktree", "action4_repo_hide", "action5_completed_cleanup")


def is_protected_root(path, extra_roots=()):
    rp = _real(path)
    if rp == _real(WORKSPACE_ROOT) or _under(rp, BOTS_DIR):
        return True
    if rp == WORKSPACE_TMP_ROOT or rp in WORKSPACE_TMP_PARTITION_ROOTS or _under(rp, STATIC_ENV_ROOT):
        return True
    if any(_under(rp, r) for r in PERMANENT_ROOTS):
        return True
    return any(rp == _real(r) for r in extra_roots)


def _is_allowed_external_worktree(path):
    try:
        rel = os.path.relpath(_real(path), _real(WORKSPACE_ROOT))
    except (OSError, ValueError):
        return False
    parts = rel.split(os.sep)
    if len(parts) != 2 or any(p in ("", ".", "..") for p in parts):
        return False
    parent, name = parts
    if parent == "framework":
        return name.startswith("torch-")
    if parent == "project-a":
        return name.startswith("project-a-")
    if parent == "skills":
        return name.startswith("shared-skills-")
    if parent == "environment":
        return "-" in name
    return parent in ("torch", "project-a-mr90-consolidated", "shared-skills")


def _parse_linked_mrs(raw):
    try:
        vals = json.loads(raw) if isinstance(raw, str) else (raw or [])
        if not isinstance(vals, list): return None
        out = []
        for v in vals:
            if not (isinstance(v, str) and "#" in v): return None
            repo, iid = v.rsplit("#", 1)
            if not repo.strip() or not iid.strip().isdigit(): return None
            out.append((repo.strip(), int(iid)))
        return out
    except Exception: return None
def _load_completion_maps():
    global _MRS, _ITEMS, _COMPLETION_LEDGER_OK
    mrs, items = {}, {}
    ok = False
    try:
        con = sqlite3.connect(f"file:{MR_LEDGER_DB}?mode=ro", uri=True, timeout=5.0)
        try:
            mrs = {(str(r[0]), int(r[1])): str(r[2] or "").strip().lower() for r in con.execute("select repo, iid, state from mrs")}
            for r in con.execute("select item_id, status, linked_mrs from item_meta"):
                try: items[int(r[0])] = (str(r[1] or "").strip().lower(), _parse_linked_mrs(r[2]))
                except (TypeError, ValueError): pass
            ok = True
        finally: con.close()
    except Exception: mrs, items = {}, {}
    _MRS, _ITEMS, _COMPLETION_LEDGER_OK = mrs, items, ok
def _canonical_repo(repo_alias):
    raw = str(repo_alias or "").strip(); key = raw.lower()
    if key in REPO_ALIASES:
        return REPO_ALIASES[key], key
    matches = [k for k, v in REPO_ALIASES.items() if str(v).strip().lower() == key]
    return (raw, matches[0] if len(matches) == 1 else None) if matches else (None, None)
def _repo_alias_for_repo(repo):
    text = " ".join(str((repo or {}).get(k) or "") for k in ("path", "displayName", "name")).lower(); hits = [k for k in REPO_ALIASES if re.search(rf"(?:^|[^a-z0-9]){re.escape(k)}(?:$|[^a-z0-9])", text)]
    return hits[0] if len(hits) == 1 else ""
def _completion_text(path, branch, refs=()):
    refs = [refs] if isinstance(refs, str) else list(refs or ())
    return " ".join([os.path.basename(os.path.normpath(str(path or ""))), str(branch or "")] + [str(r) for r in refs])
def classify_completion(path, branch, repo_alias, refs=()):
    canonical, alias = _canonical_repo(repo_alias)
    text = _completion_text(path, branch, refs)
    mr_links = set()
    if canonical:
        alt = r"mr|!" + (r"|" + re.escape(alias) if alias else "")
        mr_links = {(canonical, int(m.group(1))) for m in re.finditer(rf"(?:^|[^a-z0-9])(?:{alt})[-_]?(\d{{1,5}})(?:$|[^a-z0-9])", text, re.I)}
    item_ids = {int(m.group(1)) for m in re.finditer(r"(?:^|[^a-z0-9])item[-_]?(\d{1,5})(?:$|[^a-z0-9])", text, re.I)}
    if any(_MRS.get(k) == "open" for k in mr_links): return "active"
    for iid in item_ids:
        if iid not in _ITEMS: return "unknown"
        status, linked = _ITEMS[iid]
        if status not in ("done", "canceled"): return "active"
        if linked is None: return "unknown"
        states = [_MRS.get(lk) for lk in linked]
        if any(s == "open" for s in states): return "active"
        if any(s not in ("merged", "closed") for s in states): return "unknown"
    if any(_MRS.get(k) not in ("merged", "closed") for k in mr_links): return "unknown"
    return "completed" if (mr_links or item_ids) else "unknown"
def _has_completion_refs(path, branch, refs=(), repo_alias=""):
    text = _completion_text(path, branch, refs)
    if re.search(r"(?:^|[^a-z0-9])(?:item[-_]?\d{1,5}|(?:mr|!)[-_]?\d{1,5})(?:$|[^a-z0-9])", text, re.I):
        return True
    aliases = set(REPO_ALIASES)
    for value in list(REPO_ALIASES.values()) + ([repo_alias] if repo_alias else []):
        raw = str(value or "").strip()
        if raw:
            aliases.add(raw)
            aliases.add(raw.rstrip("/").rsplit("/", 1)[-1])
    aliases = sorted({a.lower() for a in aliases if a}, key=len, reverse=True)
    if not aliases:
        return False
    alt = "|".join(re.escape(a) for a in aliases)
    if re.search(rf"(?:^|[^a-z0-9])(?:{alt})[-_]?\d+(?:$|[^a-z0-9])", text, re.I):
        return True
    # Project-prefixed IDs (e.g. pooling14002) cannot be safely bound without an alias; protect unknown refs.
    return bool(re.search(r"(?:^|[^a-z0-9])[a-z][a-z_]*\d{4,5}(?:$|[^a-z0-9])", text, re.I))
_MANAGED_ARTIFACT_REPO_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MANAGED_ARTIFACT_SLUG_RE = re.compile(r"^[0-9a-f]{12}-[0-9a-f]{12}$")
def _is_managed_review_artifact(path):
    try:
        rp, root = _real(path), _real(os.path.join(ORCA_ROOT, "review-artifacts"))
        rel = os.path.relpath(rp, root)
    except (OSError, ValueError):
        return False
    if os.path.islink(path) or not rel or rel == ".." or rel.startswith(".." + os.sep):
        return False
    parts = rel.split(os.sep)
    return len(parts) == 2 and bool(_MANAGED_ARTIFACT_REPO_RE.match(parts[0]) and _MANAGED_ARTIFACT_SLUG_RE.match(parts[1].lower()))
def _artifact_repo_alias(path, alias):
    if alias: return alias
    try:
        rel = os.path.relpath(_real(path), _real(os.path.join(ORCA_ROOT, "review-artifacts")))
    except (OSError, ValueError):
        return ""
    if not rel or rel == ".." or rel.startswith(".." + os.sep):
        return ""
    seg = rel.split(os.sep)[0].strip().lower()
    if seg in REPO_ALIASES: return seg
    if seg in ("shared-skills", "serving-common-skills"): return "skills" if "skills" in REPO_ALIASES else ""
    if seg in ("orca-setups",): return "orca_setups" if "orca_setups" in REPO_ALIASES else ""
    return _repo_alias_for_repo({"path": seg, "displayName": seg, "name": seg})
def _unseal_tree_no_symlink(target, allowed_root):
    root, rp = _real(allowed_root), _real(target)
    if rp == root or not rp.startswith(root.rstrip(os.sep) + os.sep) or os.path.islink(target) or not os.path.exists(rp): return False
    paths, parent = [rp], os.path.dirname(rp)
    if parent != root and parent.startswith(root + os.sep): paths.append(parent)
    if os.path.isdir(rp):
        for dirpath, dirnames, filenames in os.walk(rp, followlinks=False):
            paths += [dirpath] + [os.path.join(dirpath, n) for n in dirnames + filenames]
    for p in paths:
        if os.path.islink(p): continue
        try: os.chmod(p, os.stat(p).st_mode | (0o700 if os.path.isdir(p) else 0o600))
        except OSError: pass
    return True
def _run_cleanup_item(item, env):
    op = item.get("op")
    if op == "unseal_rm":
        if not _unseal_tree_no_symlink(item["path"], item["allowed_root"]): return False, "unseal_rejected"
        try:
            shutil.rmtree(item["path"]) if os.path.isdir(item["path"]) and not os.path.islink(item["path"]) else os.unlink(item["path"])
            return True, "ok"
        except Exception as exc: return False, str(exc)[:160]
    if op == "unseal_cmd" and not _unseal_tree_no_symlink(item["path"], item["allowed_root"]): return False, "unseal_rejected"
    return execute_action(item["cmd"], env)
def _worktree_protection_sets(env, wl):
    paths = {_real(w["path"]) for w in wl if isinstance(w, dict) and w.get("path")}
    locked = {_real(w["path"]) for w in wl if isinstance(w, dict) and w.get("locked") and w.get("path")}
    for repo in MAIN_REPOS:
        if not os.path.isdir(repo): continue
        rc, text, _ = run_cmd(["git", "-C", repo, "worktree", "list", "--porcelain"], env)
        if rc == 0:
            for e in parse_porcelain(text):
                paths.add(_real(e["path"]))
                if e.get("locked"): locked.add(_real(e["path"]))
    return paths, locked
def _cleanup_guard_reason(path, extra_roots, protected_roots, allow=None):
    rp = _real(path)
    if os.path.islink(path) or rp in _LOCKED_WT_PATHS or is_protected_root(path, extra_roots): return "protected_root_or_locked"
    ws = _real(WORKSPACE_ROOT)
    for rr in [_real(r) for r in list(protected_roots) + list(_WORKTREE_PATHS)]:
        if rr == rp:
            return "protected_or_worktree"
        elif _under(rp, rr):
            if rr != ws: return "inside_protected_or_worktree"
        elif _under(rr, rp): return "ancestor_of_protected_or_worktree"
    git_marker = os.path.join(rp, ".git")
    if os.path.lexists(git_marker):
        if not (allow and rp == _real(allow) and os.path.isdir(git_marker) and not os.path.islink(git_marker)):
            return "contains_git"
    return ""
def _artifact_entries():
    out, seen = [], set()
    for spec in ARTIFACT_GLOBS:
        pattern, alias = str(spec.get("glob") or ""), str(spec.get("repo_alias") or ""); p = os.path.abspath(os.path.expanduser(pattern)); parts = p.split(os.sep)
        idx = next((i for i, part in enumerate(parts) if any(ch in part for ch in "*?[")), len(parts))
        root = (os.sep.join(parts[:idx]) or os.sep) if idx < len(parts) else os.path.dirname(p)
        for path in sorted(glob.glob(os.path.expanduser(pattern), recursive=True)):
            base = os.path.basename(path.rstrip(os.sep)).lower()
            rp = _real(path)
            if rp in seen or os.path.islink(path) or not os.path.exists(path) or base == "readme.md" or base.endswith((".md", ".patch")): continue
            seen.add(rp)
            out.append((path, root, alias))
    return out
def process_completed_cleanup(s, wl, ps_by_id, repos_by_id, env, orca, now_ms, live, budget, extra_roots):
    seen, roots = set(), list(dict.fromkeys(list(PERMANENT_ROOTS) + list(extra_roots) + [WORKSPACE_ROOT, BOTS_DIR]))
    for path, root, alias in _artifact_entries():
        rp = _real(path)
        if rp in seen or not os.path.exists(path) or _cleanup_guard_reason(path, extra_roots, roots): continue
        try: idle = max(0.0, (now_ms - int(os.stat(rp).st_mtime * 1000)) / 3600000.0)
        except OSError: continue
        alias = _artifact_repo_alias(path, alias)
        if idle < GRACE_ARTIFACT_H:
            mark_protected(s, path, "artifact_below_completed_ttl", idle, "artifact", name=os.path.basename(rp)); continue
        if not _COMPLETION_LEDGER_OK:
            mark_protected(s, path, "artifact_ledger_unavailable", idle, "artifact", name=os.path.basename(rp)); continue
        completion = classify_completion(path, "", alias, ())
        if completion != "completed":
            managed_unref = (_is_managed_review_artifact(path) and completion == "unknown"
                             and not _has_completion_refs(path, "", (), alias))
            if not managed_unref:
                reason = "artifact_open_or_unresolved" if completion == "active" else "artifact_not_completed"
                mark_protected(s, path, reason, idle, "artifact", name=os.path.basename(rp)); continue
        seen.add(rp)
        item = {"path": path, "repo_alias": alias, "idle_hours": round(idle, 2), "op": "unseal_rm", "allowed_root": root}
        add_candidate(s, "action5_completed_cleanup", item, live, env, budget, "action5", s.get("max_remove"))
def build_env():
    env = dict(os.environ, HOME=os.environ.get("HOME", HOME), TZ=os.environ.get("TZ", "Asia/Shanghai"))
    extra = [os.path.join(HOME, ".local", "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    env["PATH"] = ":".join(dict.fromkeys(extra + [p for p in env.get("PATH", "").split(":") if p]))
    orca = env.get("ORCA_CLI_COMMAND") or os.path.join(ORCA_ROOT, "cli", "bin", "orca")
    env["ORCA_CLI_COMMAND"] = orca if os.path.exists(orca) else "orca"
    for key in ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE", "ORCA_STRUCTURED_SESSION"):
        env.pop(key, None)
    return env


def run_cmd(cmd, env, timeout=120):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 127, "", str(exc)


def run_json(cmd, env):
    rc, out, err = run_cmd(cmd, env, 60)
    if rc != 0:
        return None, f"rc={rc}: {err.strip()[:160]}"
    try:
        return json.loads(out), None
    except Exception as exc:
        return None, f"invalid JSON: {exc}"


def load_orca_state(orca, env):
    calls = [
        ("worktrees", [orca, "worktree", "list", "--limit", "100000", "--json"]),
        ("worktrees", [orca, "worktree", "ps", "--limit", "100000", "--json"]),
        ("repos", [orca, "repo", "list", "--json"]),
    ]
    out = []
    for key, cmd in calls:
        doc, err = run_json(cmd, env)
        res = doc.get("result") if isinstance(doc, dict) else None
        rows = res.get(key) if isinstance(res, dict) else None
        total = res.get("totalCount") if isinstance(res, dict) else None
        if not err and (not isinstance(doc, dict) or doc.get("ok") is not True):
            err = "orca response ok!=true"
        elif not err and not isinstance(rows, list):
            err = f"orca response missing result.{key}"
        elif not err and isinstance(res, dict) and res.get("truncated") is True:
            err = "orca response truncated: truncated=true"
        elif not err and isinstance(total, int) and total > len(rows):
            err = f"orca response truncated: totalCount={total} rows={len(rows)}"
        if err:
            return None, f"{' '.join(cmd[1:3])} failed: {err}"
        out.append(rows)
    return out, None


def iter_agents(ps):
    stack = list((ps or {}).get("agents") or [])
    while stack:
        agent = stack.pop()
        if isinstance(agent, dict):
            yield agent
            stack.extend(agent.get("children") or [])


def effective_last_ts(wt, ps, include_dir_mtime=True):
    vals = [wt.get("lastActivityAt"), wt.get("createdAt")]
    if ps:
        vals += [ps.get("lastActivityAt"), ps.get("createdAt")] + [a.get("updatedAt") for a in iter_agents(ps)]
    if include_dir_mtime:
        try:
            vals.append(os.stat(wt.get("path") or "").st_mtime * 1000)
        except OSError:
            pass
    return max((int(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0), default=0)


def _load_protocols_module():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("ORCA_PROTOCOLS_PATH"),
        os.path.join(os.path.dirname(os.path.dirname(here)), "shared-rules", "common", "protocols.py"),
        os.path.expanduser("~/.orca/bots/shared-rules/common/protocols.py"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            spec = importlib.util.spec_from_file_location("_item616_worktree_protocols", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "parse_headers") and hasattr(mod, "ACTION_KINDS"):
                return mod
        except Exception:
            continue
    return None


def _worktree_id_keys(worktree_id):
    raw = str(worktree_id or "").strip()
    if not raw:
        return [], None
    keys = [raw]
    path = None
    if "::" in raw:
        head, tail = raw.split("::", 1)
        if head:
            keys.append(head)
        if tail.startswith("/"):
            path = tail
    elif raw.startswith("/"):
        path = raw
    return list(dict.fromkeys(keys)), path


def _purpose_from_actions(actions):
    known = [a for a in actions if a in REVIEW_DISPATCH_ACTIONS or a in DEVELOPMENT_DISPATCH_ACTIONS]
    if not known or len(known) != len(actions):
        return "unknown"
    if all(a in REVIEW_DISPATCH_ACTIONS for a in known):
        return "review"
    if all(a in DEVELOPMENT_DISPATCH_ACTIONS for a in known):
        return "development"
    return "unknown"


def load_worktree_dispatch_metadata(env=None, db_path=None):
    path = db_path or (env or {}).get("ORCA_ORCHESTRATION_DB") or ORCHESTRATION_DB_PATH
    path = os.path.abspath(os.path.expanduser(str(path)))
    meta = {"dbPath": path, "available": False, "error": None, "byPath": {}, "byId": {}}
    if not os.path.isfile(path):
        meta["error"] = "orchestration_db_missing"
        return meta
    protocols = _load_protocols_module()
    if protocols is None:
        meta["error"] = "protocols_unavailable"
        return meta
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            con.execute("PRAGMA query_only=ON")
            wd_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(worker_dispatches)").fetchall()}
            if "action" in wd_cols:
                rows = con.execute(
                    "SELECT dispatch_id, worktree_id, action FROM worker_dispatches"
                ).fetchall()
                has_direct_action = True
            else:
                rows = con.execute(
                    "SELECT wd.dispatch_id, wd.worktree_id, t.task_title "
                    "FROM worker_dispatches wd "
                    "JOIN dispatch_contexts dc ON dc.id = wd.dispatch_id "
                    "JOIN tasks t ON t.id = dc.task_id"
                ).fetchall()
                has_direct_action = False
        finally:
            con.close()
    except Exception as exc:
        meta["error"] = f"orchestration_db_error: {type(exc).__name__}: {exc}"
        return meta
    meta["available"] = True
    records_by_path = {}
    for dispatch_id, worktree_id, action_or_title in rows:
        if has_direct_action:
            if isinstance(action_or_title, (list, tuple)):
                actions = [str(a).strip() for a in action_or_title if isinstance(a, str) and str(a).strip()]
            elif isinstance(action_or_title, str) and action_or_title.strip():
                actions = [action_or_title.strip()]
            else:
                actions = []
        else:
            actions = protocols.parse_headers(action_or_title or "")["actions"]
        purpose = _purpose_from_actions(actions)
        rec = {
            "purpose": purpose,
            "actions": list(actions),
            "dispatchId": str(dispatch_id or ""),
            "worktreeId": str(worktree_id or ""),
            "source": "orchestration.worker_dispatches",
        }
        keys, path_hint = _worktree_id_keys(worktree_id)
        for key in keys:
            prev = meta["byId"].get(key)
            if prev is None:
                meta["byId"][key] = rec
            elif prev.get("purpose") != purpose:
                merged = dict(prev)
                merged["purpose"] = "unknown"
                merged["conflict"] = True
                meta["byId"][key] = merged
        if path_hint:
            rp = _real(path_hint)
            prev = records_by_path.get(rp)
            if prev is None:
                records_by_path[rp] = rec
            else:
                merged = dict(prev)
                if prev.get("purpose") != purpose:
                    merged["purpose"] = "unknown"
                    merged["conflict"] = True
                records_by_path[rp] = merged
    meta["byPath"] = records_by_path
    return meta


def resolve_worktree_purpose(path, worktree_id="", metadata=None, env=None):
    """Return (purpose, source, detail) using explicit metadata only; unknown protects."""
    meta_file = os.path.join(path, WORKTREE_META_FILENAME)
    if os.path.exists(meta_file):
        try:
            with open(meta_file, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception as exc:
            return "unknown", "worktree_meta", f"invalid_json:{type(exc).__name__}"
        if not isinstance(doc, dict):
            return "unknown", "worktree_meta", "not_object"
        purpose = doc.get("purpose")
        if not isinstance(purpose, str) or purpose not in WORKTREE_META_PURPOSES:
            return "unknown", "worktree_meta", f"invalid_purpose:{purpose!r}"
        return purpose, "worktree_meta", f"purpose={purpose}"
    if metadata is None:
        metadata = load_worktree_dispatch_metadata(env)
    if not metadata.get("available"):
        return "unknown", "orchestration_db", metadata.get("error") or "unavailable"
    rec = metadata.get("byPath", {}).get(_real(path))
    if rec is None:
        keys, _ = _worktree_id_keys(worktree_id)
        for key in keys:
            rec = metadata.get("byId", {}).get(key)
            if rec is not None:
                break
    if rec is None:
        return "unknown", "orchestration.worker_dispatches", "no_structured_metadata"
    purpose = rec.get("purpose")
    if purpose not in WORKTREE_META_PURPOSES:
        return "unknown", rec.get("source") or "orchestration.worker_dispatches", f"purpose={purpose}:actions={','.join(rec.get('actions') or [])}"
    return purpose, rec.get("source") or "orchestration.worker_dispatches", f"actions={','.join(rec.get('actions') or [])}"


def wl_guard_reason(wt, ps):
    p = ps or {}
    if wt.get("isPinned") or wt.get("isActive") or p.get("isPinned") or p.get("isActive"):
        return "pinned_or_active"
    if p.get("status") == "working" or any(a.get("state") == "working" for a in iter_agents(ps)):
        return "working"
    if (p.get("liveTerminalCount") or 0) > 0 or p.get("hasAttachedPty") or (p.get("unverifiableTerminalCount") or 0) > 0:
        return "live_terminal_or_pty"
    if any(bool(obj.get(k)) for obj in (wt, p) for k in LINK_FIELDS):
        return "linked_item_or_mr"
    if wt.get("childWorktreeIds") or p.get("childWorktreeIds"):
        return "has_child_worktrees"
    return None


def git_clean(path, env):
    rc, out, _ = run_cmd(["git", "-C", path, "status", "--porcelain"], env)
    return (sum(1 for line in out.splitlines() if line.strip()), None) if rc == 0 else (None, f"git_status_failed_rc{rc}")


def git_unpushed_or_unreachable(path, env, detached):
    # `--not` toggles in git rev-list, so negate all refs with a single `--not`.
    cmd = ["git", "-C", path, "rev-list", "HEAD", "--not"] + (["--branches", "--remotes", "--tags"] if detached else ["--remotes"])
    rc, out, _ = run_cmd(cmd + ["--count"], env)
    cnt = int(out.strip()) if rc == 0 and out.strip().isdigit() else None
    return cnt, (cnt is None or (detached and cnt > 0))


def _in_tmp_or_chat_scratch(rp):
    return _under(rp, "/tmp") or _under(rp, CHAT_SCRATCH) or _under(rp, WORKSPACE_TMP_ROOT)


def _git_repo_layout(path, env):
    if not path or not os.path.isdir(path):
        return None
    rc, out, _ = run_cmd(["git", "-C", path, "rev-parse", "--git-dir", "--git-common-dir"], env)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
    if rc != 0 or len(lines) < 2:
        return None
    real_path = os.path.realpath(path)
    real_git_dir = os.path.realpath(os.path.join(path, lines[0]))
    real_common_dir = os.path.realpath(os.path.join(path, lines[1]))
    if os.path.isdir(os.path.join(real_path, ".git")) and real_git_dir == real_common_dir:
        return "main", real_path, real_common_dir
    if os.path.isfile(os.path.join(real_path, ".git")) and real_git_dir != real_common_dir:
        return "linked", real_path, real_common_dir
    return None


def detect_duplicate_repos(repos, env):
    mains, linked = {}, []
    for repo in repos:
        if not isinstance(repo, dict) or repo.get("hiddenAt") or repo.get("kind") != "git":
            continue
        rid, path = str(repo.get("id") or ""), str(repo.get("path") or "")
        if not rid or not path:
            continue
        if _in_tmp_or_chat_scratch(_real(path)):
            continue
        layout = _git_repo_layout(path, env)
        if not layout:
            continue
        kind, _, common = layout
        if kind == "main":
            mains.setdefault(common, []).append(repo)
        else:
            linked.append((repo, common))
    duplicates = {}
    for repo, common in linked:
        candidates = mains.get(common) or []
        if not candidates:
            continue
        main = sorted(candidates, key=lambda r: (str(r.get("path") or ""), str(r.get("id") or "")))[0]
        duplicates[str(repo.get("id") or "")] = {"duplicate": repo, "main": main}
    return duplicates


def _entry_paired_device(obj):
    return isinstance(obj, dict) and ((obj.get("creatorProvenance") or {}).get("kind") == "paired-device")


def _entry_active_session(obj):
    if not isinstance(obj, dict):
        return False
    if obj.get("isPinned") or obj.get("isActive") or obj.get("status") == "working":
        return True
    if any(a.get("state") == "working" for a in iter_agents(obj)):
        return True
    return (obj.get("liveTerminalCount") or 0) > 0 or bool(obj.get("hasAttachedPty")) or (obj.get("unverifiableTerminalCount") or 0) > 0


def process_duplicate_repos(s, duplicates, wl_by_repo, ps_by_repo, env, orca, live, budget, max_remove):
    for rid in sorted(duplicates):
        info = duplicates[rid] if isinstance(duplicates[rid], dict) else {}
        repo, main = info.get("duplicate") or {}, info.get("main") or {}
        path, name = str(repo.get("path") or ""), str(repo.get("displayName") or "")
        wl_entries = [w for w in (wl_by_repo.get(rid) or []) if isinstance(w, dict)]
        entries = wl_entries + [p for p in (ps_by_repo.get(rid) or []) if isinstance(p, dict)]
        if any(_entry_paired_device(e) for e in entries):
            s["protected_paired_device"].append({"id": rid, "path": path, "displayName": name})
            continue
        if any(_entry_active_session(e) for e in entries):
            mark_protected(s, path, "dup_repo_active_session", source="repo", wid=rid, name=name)
            continue
        item = {
            "id": rid, "path": path, "displayName": name, "worktrees": len(wl_entries),
            "reason": "duplicate_linked_worktree_repo",
            "main_repo_id": str(main.get("id") or ""), "main_repo_path": str(main.get("path") or ""),
            "cmd": [orca, "repo", "hide", "--repo", f"id:{rid}", "--json"],
        }
        add_candidate(s, "action4_repo_hide", item, live, env, budget, "action4", max_remove)


def empty_summary(live, review_ttl, general_ttl, max_remove, completed_ttl=None):
    if completed_ttl is None:
        completed_ttl = GRACE_WORKTREE_H
    return {
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "live" if live else "dry-run", "ok": True, "skipped_locked": False,
        "ttl_hours": {"review": review_ttl, "completed": completed_ttl, "general": general_ttl}, "max_remove": max_remove,
        "actions": {k: {"planned": [], "done": [], "failed": [], "deferred_max_remove": []} for k in ACTION_KEYS},
        "skipped_dirty": [], "skipped_unreachable_detached": [], "skipped_missing": [], "skipped_other": [],
        "protected_paired_device": [], "protected_active_or_recent": [], "protected_reasons": {}, "errors": [],
    }


def mark_protected(s, path, reason, idle_h=None, source="orca_worktree", wid=None, name=None, detail=None):
    rec = {"path": path, "reason": reason, "source": source}
    if idle_h is not None:
        rec["idle_hours"] = round(idle_h, 2)
    rec.update({k: v for k, v in (("id", wid), ("displayName", name), ("detail", detail)) if v})
    s["protected_active_or_recent"].append(rec)


def skip(s, bucket, path, **kw):
    s[bucket].append(dict(path=path, **kw))


def execute_action(cmd, env):
    rc, out, err = run_cmd(cmd, env, 180)
    if rc != 0:
        return False, f"rc={rc}: {(err or out).strip()[:200]}"
    try:
        doc = json.loads(out)
    except Exception:
        return True, "ok"
    if isinstance(doc, dict) and doc.get("ok") is False:
        return False, str(doc.get("error") or "ok=false")[:200]
    return True, "ok"


def add_candidate(s, key, item, live, env, budget, bkey, limit):
    act = s["actions"][key]
    if limit and budget[bkey] >= limit:
        act["deferred_max_remove"].append(item)
        return
    budget[bkey] += 1
    act["planned"].append(item)
    if live:
        ok, msg = _run_cleanup_item(item, env)
        act["done" if ok else "failed"].append(item if ok else dict(item, error=msg))
        if not ok:
            s["errors"].append(f"action_failed:{key}:{item.get('path')}:{msg}")


def process_orca_worktrees(
    s, wl, ps_by_id, repos_by_id, env, orca, now_ms, review_ttl, general_ttl, max_remove, live, budget, extra_roots,
    completed_ttl=None, duplicate_repo_ids=(), metadata=None,
):
    if completed_ttl is None:
        completed_ttl = GRACE_WORKTREE_H
    ws_root = _real(WORKSPACE_ROOT)
    dup_ids = {str(x) for x in (duplicate_repo_ids or ())}
    hidden_ids = {str(rid) for rid, r in (repos_by_id or {}).items()
                  if isinstance(r, dict) and r.get("hiddenAt")}
    ordered = sorted(
        (w for w in wl if isinstance(w, dict)),
        key=lambda w: (1 if str(w.get("repoId") or "") in dup_ids else 0,
                       1 if str(w.get("repoId") or "") in hidden_ids else 0),
    )
    groups = {}
    for wt in ordered:
        wid_key = str(wt.get("id") or "")
        path_key = str(wt.get("path") or "")
        if "::workspace:" in wid_key:
            key = ("workspace", wid_key)
        elif path_key:
            key = ("path", _real(path_key))
        else:
            key = ("entry", id(wt))
        groups.setdefault(key, []).append(wt)
    for entries in groups.values():
        wt = entries[0]
        wid, path, name = str(wt.get("id") or ""), str(wt.get("path") or ""), str(wt.get("displayName") or "")
        ps = ps_by_id.get(wid)
        group_ps = [ps_by_id.get(str(w.get("id") or "")) for w in entries]
        if (any(((w.get("creatorProvenance") or {}).get("kind") == "paired-device") for w in entries)
                or any((((p or {}).get("creatorProvenance") or {}).get("kind") == "paired-device") for p in group_ps)):
            s["protected_paired_device"].append({"id": wid, "path": path, "displayName": name})
            continue
        if _real(path) in _LOCKED_WT_PATHS or any(w.get("locked") for w in entries):
            mark_protected(s, path, "worktree_locked", wid=wid, name=name)
            continue
        eff_prov = (wt.get("creatorProvenance") or {}).get("kind") or ((ps or {}).get("creatorProvenance") or {}).get("kind")
        is_ws_meta = "::workspace:" in wid and _real(path) == ws_root
        if not is_ws_meta and is_protected_root(path, extra_roots):
            reason = "main_worktree" if any(w.get("isMainWorktree") for w in entries) else "protected_root"
        elif any(w.get("isMainWorktree") for w in entries):
            reason = "main_worktree"
        else:
            reason = None
            for w, p in zip(entries, group_ps):
                reason = wl_guard_reason(w, p)
                if reason:
                    break
        if reason:
            mark_protected(s, path, reason, wid=wid, name=name)
            continue
        if is_ws_meta and ps is None:
            mark_protected(s, path, "workspace_missing_ps", source="workspace_metadata", wid=wid, name=name)
            continue
        if is_ws_meta:
            last_ts = effective_last_ts(wt, ps, include_dir_mtime=False)
        else:
            last_ts = max(effective_last_ts(w, p) for w, p in zip(entries, group_ps))
        if last_ts <= 0:
            mark_protected(s, path, "unknown_last_activity", wid=wid, name=name)
            continue
        idle = max(0.0, (now_ms - last_ts) / 3600000.0)
        ih = round(idle, 2)
        if is_ws_meta:
            if eff_prov == "host" and idle >= general_ttl:
                item = {"id": wid, "path": path, "displayName": name, "idle_hours": ih,
                        "cmd": [orca, "worktree", "rm", "--worktree", f"id:{wid}", "--json"]}
                add_candidate(s, "action2_workspace_metadata", item, live, env, budget, "shared", max_remove)
            else:
                reason = "workspace_provenance_not_host" if eff_prov != "host" else "below_general_ttl"
                mark_protected(s, path, reason, idle, "workspace_metadata", wid, name)
            continue
        if "::workspace:" in wid:
            mark_protected(s, path, "workspace_metadata_other_path", idle, "workspace_metadata", wid, name)
            continue
        repo = repos_by_id.get(str(wt.get("repoId") or ""), {})
        if repo.get("kind") != "git" or ps is None or ps.get("workspaceKind") != "git":
            reason = "not_git_repo" if repo.get("kind") != "git" else "workspace_kind_not_git"
            mark_protected(s, path, reason, idle, wid=wid, name=name)
            continue
        if idle < min(review_ttl, completed_ttl, general_ttl):
            mark_protected(s, path, "below_review_ttl", idle, wid=wid, name=name)
            continue
        if not os.path.isdir(path):
            skip(s, "skipped_missing", path, id=wid, idle_hours=ih, source="action1")
            continue
        if not os.path.isfile(os.path.join(path, ".git")):
            skip(s, "skipped_other", path, id=wid, reason="not_independent_git_worktree", idle_hours=ih)
            continue
        dirty_n, gerr = git_clean(path, env)
        if gerr:
            skip(s, "skipped_other", path, id=wid, reason=gerr, idle_hours=ih)
            continue
        if dirty_n:
            skip(s, "skipped_dirty", path, id=wid, dirty_files=dirty_n, idle_hours=ih, source="action1")
            continue
        rc, br_out, _ = run_cmd(["git", "-C", path, "symbolic-ref", "-q", "HEAD"], env)
        branch = br_out.strip()[len("refs/heads/"):] if rc == 0 and br_out.strip().startswith("refs/heads/") else None
        if rc not in (0, 1) or (rc == 0 and branch is None):
            skip(s, "skipped_other", path, id=wid, reason=f"git_symbolic_ref_failed_rc{rc}", idle_hours=ih)
            continue
        detached = branch is None
        cnt, bad = git_unpushed_or_unreachable(path, env, detached)
        if detached and bad:
            skip(s, "skipped_unreachable_detached", path, id=wid, unreachable=cnt, idle_hours=ih, source="action1")
            continue
        if not detached and cnt is None:
            skip(s, "skipped_other", path, id=wid, reason="unpushed_check_failed", idle_hours=ih)
            continue
        unpushed = None if detached else cnt
        purpose, meta_source, meta_detail = resolve_worktree_purpose(path, wid, metadata=metadata, env=env)
        if purpose == "unknown":
            mark_protected(s, path, "worktree_metadata_unknown", idle, wid=wid, name=name, source=meta_source, detail=meta_detail)
            continue
        review = purpose == "review"
        repo_aliases = []
        for w in entries:
            alias = _repo_alias_for_repo(repos_by_id.get(str(w.get("repoId") or ""), {}))
            if alias not in repo_aliases:
                repo_aliases.append(alias)
        if not repo_aliases:
            repo_aliases = [""]
        refs = tuple(str(w.get("displayName") or "") for w in entries if w.get("displayName"))
        completions = [classify_completion(path, branch or "", alias, refs) for alias in repo_aliases]
        completion = ("active" if "active" in completions else
                      "unknown" if "unknown" in completions else
                      "completed" if "completed" in completions else "unknown")
        if not review:
            if completion == "active":
                mark_protected(s, path, "active_item_or_mr", idle, wid=wid, name=name)
                continue
            if completion == "unknown" and any(_has_completion_refs(path, branch or "", refs, alias) for alias in repo_aliases):
                mark_protected(s, path, "unknown_item_or_mr", idle, wid=wid, name=name)
                continue
        need_ttl = review_ttl if review else (completed_ttl if completion == "completed" else general_ttl)
        if idle < need_ttl:
            reason = "below_review_ttl" if review else ("below_completed_ttl" if completion == "completed" else "below_general_ttl")
            mark_protected(s, path, reason, idle, wid=wid, name=name)
            continue
        delete_branch = (not detached) and (not review) and (unpushed == 0)
        preserve_branch = bool((not detached) and (not delete_branch))
        cmd = [orca, "worktree", "rm", "--worktree", f"id:{wid}"] + (["--delete-branch"] if delete_branch else []) + ["--json"]
        item = {"id": wid, "path": path, "displayName": name, "idle_hours": ih, "detached": detached, "branch": branch,
                "unpushed": unpushed, "review": review, "delete_branch": delete_branch, "preserve_branch": preserve_branch,
                "ttl_hours": need_ttl, "cmd": cmd}
        add_candidate(s, "action1_git_worktree", item, live, env, budget, "shared", max_remove)


def parse_porcelain(out):
    entries = []
    for block in out.strip().split("\n\n") if out.strip() else []:
        entry = {"path": "", "detached": False, "prunable": False, "locked": False, "bare": False, "branch": None}
        for line in block.splitlines():
            key = line.split(" ", 1)[0]
            if key == "worktree":
                entry["path"] = line[9:]
            elif key == "branch":
                entry["branch"] = line[7:]
            elif key in ("detached", "bare", "prunable", "locked"):
                entry[key] = True
        if entry["path"]:
            entries.append(entry)
    return entries


def process_native_repos(s, wl_paths, env, now_ms, review_ttl, max_remove, live, budget, general_ttl=24.0, extra_roots=(), active_paths=(), completed_ttl=None, metadata=None):
    if completed_ttl is None:
        completed_ttl = GRACE_WORKTREE_H
    for repo in MAIN_REPOS:
        if not os.path.isdir(repo):
            continue
        rc, out, err = run_cmd(["git", "-C", repo, "worktree", "list", "--porcelain"], env)
        if rc != 0:
            s["errors"].append(f"native_worktree_list_failed:{repo}:rc={rc}:{err.strip()[:120]}")
            continue
        entries = parse_porcelain(out)
        prunable = [e["path"] for e in entries if e["prunable"] and not e["bare"] and _real(e["path"]) != _real(repo) and not os.path.exists(e["path"])]
        if prunable:
            item = {"repo": repo, "paths": prunable, "cmd": ["git", "-C", repo, "worktree", "prune"]}
            act = s["actions"]["action3a_prune"]
            act["planned"].append(item)
            if live:
                ok, msg = execute_action(item["cmd"], env)
                act["done" if ok else "failed"].append(item if ok else dict(item, error=msg))
                if not ok:
                    s["errors"].append(f"action_failed:action3a_prune:{repo}:{msg}")
        for e in entries:
            path, rp = e["path"], _real(e["path"])
            if e["bare"] or rp == _real(repo) or rp in wl_paths or not os.path.isdir(path):
                continue
            if rp.startswith(CHAT_SCRATCH + os.sep):
                if not os.path.isfile(os.path.join(path, ".git")):
                    if e["locked"]: skip(s, "skipped_other", path, reason="scratch_worktree_locked", source="action3b"); continue
                    chat_id = os.path.relpath(rp, CHAT_SCRATCH).split(os.sep)[0]
                    try: newest = max(os.stat(path).st_mtime, os.stat(os.path.join(CHAT_SCRATCH, chat_id)).st_mtime)
                    except OSError: skip(s, "skipped_other", path, reason="scratch_chat_dir_missing", source="action3b"); continue
                    idle = max(0.0, (now_ms - int(newest * 1000)) / 3600000.0)
                    if idle < review_ttl: mark_protected(s, path, "scratch_recent", idle, "scratch_worktree", name=os.path.basename(path)); continue
                    item = {"repo": repo, "path": path, "chat_id": chat_id, "idle_hours": round(idle, 2), "op": "unseal_rm", "allowed_root": CHAT_SCRATCH}
                    add_candidate(s, "action3b_scratch_worktree", item, live, env, budget, "shared", max_remove); continue
                if e["prunable"] or e["locked"]:
                    reason = "scratch_worktree_locked" if e["locked"] else "not_independent_git_worktree"
                    skip(s, "skipped_other", path, reason=reason, source="action3b"); continue
                chat_id = os.path.relpath(rp, CHAT_SCRATCH).split(os.sep)[0]
                try:
                    path_mtime = os.stat(path).st_mtime
                    git_mtime = os.stat(os.path.join(path, ".git")).st_mtime
                except OSError:
                    skip(s, "skipped_other", path, reason="scratch_path_stat_failed", source="action3b")
                    continue
                try:
                    parent_mtime = os.stat(os.path.dirname(path.rstrip(os.sep))).st_mtime
                    chat_mtime = os.stat(os.path.join(CHAT_SCRATCH, chat_id)).st_mtime
                except OSError:
                    skip(s, "skipped_other", path, reason="scratch_chat_dir_missing", source="action3b")
                    continue
                newest = max(path_mtime, git_mtime, parent_mtime, chat_mtime)
                idle = max(0.0, (now_ms - int(newest * 1000)) / 3600000.0)
                ih = round(idle, 2)
                if idle < review_ttl:
                    mark_protected(s, path, "scratch_recent", idle, "scratch_worktree", name=os.path.basename(path))
                    continue
                if not e["detached"]:
                    skip(s, "skipped_other", path, reason="scratch_not_detached", idle_hours=ih, source="action3b")
                    continue
                dirty_n, gerr = git_clean(path, env)
                if gerr:
                    skip(s, "skipped_other", path, reason=gerr, idle_hours=ih, source="action3b")
                    continue
                if dirty_n:
                    skip(s, "skipped_dirty", path, dirty_files=dirty_n, idle_hours=ih, source="action3b")
                    continue
                cnt, bad = git_unpushed_or_unreachable(path, env, True)
                if bad:
                    skip(s, "skipped_unreachable_detached", path, unreachable=cnt, idle_hours=ih, source="action3b")
                    continue
                item = {"repo": repo, "path": path, "chat_id": chat_id, "detached": True, "unpushed": 0, "review": True, "ttl_hours": review_ttl, "idle_hours": ih, "op": "unseal_cmd", "allowed_root": CHAT_SCRATCH, "cmd": ["git", "-C", repo, "worktree", "remove", path]}
                add_candidate(s, "action3b_scratch_worktree", item, live, env, budget, "shared", max_remove)
                continue
            if not _is_allowed_external_worktree(path):
                continue
            name = os.path.basename(path.rstrip("/"))
            if is_protected_root(path, extra_roots):
                mark_protected(s, path, "protected_root", source="native_external", name=name); continue
            if e.get("locked") or rp in _LOCKED_WT_PATHS:
                mark_protected(s, path, "worktree_locked", source="native_external", name=name); continue
            if rp in active_paths:
                mark_protected(s, path, "active_worker", source="native_external", name=name); continue
            if e.get("prunable") or os.path.islink(path) or not os.path.isfile(os.path.join(path, ".git")):
                skip(s, "skipped_other", path, reason="not_independent_git_worktree", source="native_external"); continue
            try:
                path_mtime = os.stat(path).st_mtime
            except OSError:
                skip(s, "skipped_other", path, reason="native_path_stat_failed", source="native_external"); continue
            idle = max(0.0, (now_ms - int(path_mtime * 1000)) / 3600000.0)
            ih = round(idle, 2)
            if idle < min(review_ttl, completed_ttl, general_ttl):
                mark_protected(s, path, "below_review_ttl", idle, source="native_external", name=name); continue
            dirty_n, gerr = git_clean(path, env)
            if gerr:
                skip(s, "skipped_other", path, reason=gerr, idle_hours=ih, source="native_external"); continue
            if dirty_n:
                skip(s, "skipped_dirty", path, dirty_files=dirty_n, idle_hours=ih, source="native_external"); continue
            branch = e.get("branch") or ""
            if branch.startswith("refs/heads/"): branch = branch[len("refs/heads/"):]
            detached = bool(e.get("detached")) or not branch
            if not detached:
                rc_b, br_out, _ = run_cmd(["git", "-C", path, "symbolic-ref", "-q", "HEAD"], env)
                if rc_b == 0 and br_out.strip().startswith("refs/heads/"):
                    branch = br_out.strip()[len("refs/heads/"):]
                elif rc_b == 1:
                    detached, branch = True, ""
                else:
                    skip(s, "skipped_other", path, reason=f"git_symbolic_ref_failed_rc{rc_b}", idle_hours=ih, source="native_external"); continue
            cnt, bad = git_unpushed_or_unreachable(path, env, detached)
            if detached and bad:
                skip(s, "skipped_unreachable_detached", path, unreachable=cnt, idle_hours=ih, source="native_external"); continue
            if not detached and cnt is None:
                skip(s, "skipped_other", path, reason="unpushed_check_failed", idle_hours=ih, source="native_external"); continue
            unpushed = None if detached else cnt
            purpose, meta_source, meta_detail = resolve_worktree_purpose(path, "", metadata=metadata, env=env)
            if purpose == "unknown":
                mark_protected(s, path, "worktree_metadata_unknown", idle, source="native_external", name=name, detail=meta_detail)
                continue
            review = purpose == "review"
            repo_alias = _repo_alias_for_repo({"path": path, "displayName": name, "name": name})
            completion = classify_completion(path, branch, repo_alias, (name,))
            if not review:
                if completion == "active":
                    mark_protected(s, path, "active_item_or_mr", idle, source="native_external", name=name); continue
                if completion == "unknown" and _has_completion_refs(path, branch, (name,), repo_alias):
                    mark_protected(s, path, "unknown_item_or_mr", idle, source="native_external", name=name); continue
            need_ttl = review_ttl if review else (completed_ttl if completion == "completed" else general_ttl)
            if idle < need_ttl:
                reason = "below_review_ttl" if review else ("below_completed_ttl" if completion == "completed" else "below_general_ttl")
                mark_protected(s, path, reason, idle, source="native_external", name=name); continue
            item = {"repo": repo, "path": path, "displayName": name, "source": "native_external", "detached": detached, "branch": branch,
                    "unpushed": unpushed, "review": review, "delete_branch": False, "preserve_branch": bool(not detached),
                    "ttl_hours": need_ttl, "idle_hours": ih, "cmd": ["git", "-C", repo, "worktree", "remove", path]}
            add_candidate(s, "action1_git_worktree", item, live, env, budget, "shared", max_remove)


def process_zombie_repos(
    s, repos, wl_by_repo, ps_by_repo, env, orca, now_ms, review_ttl, max_remove, live, budget, extra_roots
):
    for repo in repos:
        if not isinstance(repo, dict) or repo.get("hiddenAt"):
            continue
        rid, path, name = str(repo.get("id") or ""), str(repo.get("path") or ""), str(repo.get("displayName") or "")
        rp = _real(path)
        in_tmp = rp.startswith("/tmp/") or _under(rp, CHAT_SCRATCH)
        in_managed_tmp = _under(rp, WORKSPACE_TMP_ROOT) and not _under(rp, STATIC_ENV_ROOT)
        if not (in_tmp or in_managed_tmp) or is_protected_root(path, extra_roots):
            continue
        entries = {}
        for wt in wl_by_repo.get(rid, []):
            entries[str(wt.get("id") or "")] = {"wt": wt, "ps": None}
        for ps in ps_by_repo.get(rid, []):
            key = str(ps.get("worktreeId") or "")
            entries.setdefault(key, {"wt": None, "ps": None})["ps"] = ps
        if not entries:
            added = repo.get("addedAt")
            if not isinstance(added, (int, float)) or isinstance(added, bool) or added <= 0:
                mark_protected(s, path, "repo_unknown_last_activity", source="repo", name=name)
                continue
            idle = max(0.0, (now_ms - int(added)) / 3600000.0)
            if idle < review_ttl:
                mark_protected(s, path, "repo_recent", idle, "repo", rid, name)
                continue
        else:
            paired = any(((slot["wt"] or {}).get("creatorProvenance") or {}).get("kind") == "paired-device"
                         or ((slot["ps"] or {}).get("creatorProvenance") or {}).get("kind") == "paired-device"
                         for slot in entries.values())
            if paired:
                s["protected_paired_device"].append({"id": rid, "path": path, "displayName": name})
                continue
            blocked, min_idle = None, None
            for slot in entries.values():
                wt_e, ps_e = slot["wt"], slot["ps"]
                reason = wl_guard_reason(wt_e or {}, ps_e)
                if reason or ps_e is None:
                    blocked = "repo_" + reason if reason else "repo_missing_ps"
                    break
                last_ts = effective_last_ts(wt_e or {"path": ps_e.get("path") or path}, ps_e)
                if last_ts <= 0:
                    blocked = "repo_unknown_last_activity"
                    break
                h = max(0.0, (now_ms - last_ts) / 3600000.0)
                min_idle = h if min_idle is None else min(min_idle, h)
            if blocked:
                mark_protected(s, path, blocked, min_idle, "repo", rid, name)
                continue
            if min_idle is None or min_idle < review_ttl:
                mark_protected(s, path, "repo_recent", min_idle, "repo", rid, name)
                continue
            idle = min_idle
        item = {"id": rid, "path": path, "displayName": name, "idle_hours": round(idle, 2), "worktrees": len(entries),
                "cmd": [orca, "repo", "hide", "--repo", f"id:{rid}", "--json"]}
        add_candidate(s, "action4_repo_hide", item, live, env, budget, "action4", max_remove)


def _live_proc_cwds():
    my_uid = os.geteuid()
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    cwds = []
    for name in names:
        if not name.isdigit():
            continue
        proc = os.path.join("/proc", name)
        cwd_path = os.path.join(proc, "cwd")
        try:
            cwd = os.readlink(cwd_path)
        except PermissionError:
            try:
                if os.lstat(cwd_path).st_uid != my_uid:
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                return None
            return None
        except FileNotFoundError:
            try:
                with open(os.path.join(proc, "stat"), encoding="utf-8", errors="replace") as fh:
                    stat_text = fh.read()
                state = stat_text.rsplit(")", 1)[1].strip().split(" ", 1)[0]
            except FileNotFoundError:
                continue
            except (OSError, IndexError):
                return None
            if state in ("Z", "X", "x"):
                continue
            return None
        except OSError:
            return None
        if cwd.endswith(" (deleted)"):
            cwd = cwd[: -len(" (deleted)")]
        cwds.append(cwd)
    return cwds


def _workspace_tmp_newest_mtime(path):
    newest = os.lstat(path).st_mtime
    if os.path.isdir(path) and not os.path.islink(path):
        with os.scandir(path) as it:
            for entry in it:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        git_dir = os.path.join(path, ".git")
        if os.path.isdir(git_dir) and not os.path.islink(git_dir):
            for rel in ("HEAD", "index"):
                try:
                    newest = max(newest, os.lstat(os.path.join(git_dir, rel)).st_mtime)
                except FileNotFoundError:
                    pass
    return newest


def process_workspace_tmp_cleanup(s, env, now_ms, live, budget, max_remove, extra_roots, active_paths):
    roots = list(dict.fromkeys(list(PERMANENT_ROOTS) + list(extra_roots) + [WORKSPACE_ROOT, BOTS_DIR]))
    handled = set()
    for act in s["actions"].values():
        for b in ("planned", "done", "failed", "deferred_max_remove"):
            for it in (act.get(b) or []):
                if isinstance(it, dict):
                    if it.get("path"):
                        handled.add(_real(str(it["path"])))
                    for p in (it.get("paths") or []):
                        handled.add(_real(str(p)))
    retained = set()
    for bucket in ("protected_active_or_recent", "protected_paired_device",
                   "skipped_dirty", "skipped_unreachable_detached", "skipped_missing", "skipped_other"):
        for rec in (s.get(bucket) or []):
            if isinstance(rec, dict) and rec.get("path"):
                retained.add(_real(str(rec["path"])))
    proc_cwds = _live_proc_cwds()
    for partition, ttl_hours in WORKSPACE_TMP_TTL_PARTITIONS:
        root = os.path.join(WORKSPACE_TMP_ROOT, partition)
        if os.path.islink(root):
            mark_protected(s, root, "workspace_tmp_partition_symlink", source="workspace_tmp", name=partition)
            continue
        if not os.path.isdir(root):
            continue
        try:
            with os.scandir(root) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            mark_protected(s, root, "workspace_tmp_partition_unreadable", source="workspace_tmp", name=partition)
            continue
        for entry in entries:
            path, name = entry.path, entry.name
            try:
                if entry.is_symlink():
                    mark_protected(s, path, "workspace_tmp_symlink", source="workspace_tmp", name=name)
                    continue
                rp = _real(path)
            except OSError:
                mark_protected(s, path, "workspace_tmp_stat_failed", source="workspace_tmp", name=name)
                continue
            if rp in handled:
                continue
            if rp == _real(root) or not _under(rp, root) or is_protected_root(path, extra_roots):
                mark_protected(s, path, "workspace_tmp_outside_or_protected", source="workspace_tmp", name=name)
                continue
            if any(_under(ap, rp) or _under(rp, ap) for ap in active_paths):
                mark_protected(s, path, "workspace_tmp_active_worktree", source="workspace_tmp", name=name)
                continue
            guard = _cleanup_guard_reason(path, extra_roots, roots, allow=rp)
            if guard:
                mark_protected(s, path, "workspace_tmp_" + guard, source="workspace_tmp", name=name)
                continue
            if any(_under(rp, rp2) or _under(rp2, rp) for rp2 in retained):
                mark_protected(s, path, "workspace_tmp_retained_by_earlier_stage", source="workspace_tmp", name=name)
                continue
            if proc_cwds is None:
                mark_protected(s, path, "workspace_tmp_proc_scan_failed", source="workspace_tmp", name=name)
                continue
            if any(_under(cwd, rp) for cwd in proc_cwds):
                mark_protected(s, path, "workspace_tmp_proc_cwd", source="workspace_tmp", name=name)
                continue
            alias = _repo_alias_for_repo({"path": path, "displayName": name, "name": name})
            completion = classify_completion(path, "", alias, (name,))
            if completion == "active" or (completion == "unknown" and _has_completion_refs(path, "", (name,), alias)):
                mark_protected(s, path, "workspace_tmp_open_item_or_mr", source="workspace_tmp", name=name)
                continue
            try:
                newest = _workspace_tmp_newest_mtime(path)
            except OSError:
                mark_protected(s, path, "workspace_tmp_stat_failed", source="workspace_tmp", name=name)
                continue
            idle = max(0.0, (now_ms - int(newest * 1000)) / 3600000.0)
            if idle < ttl_hours:
                mark_protected(s, path, "workspace_tmp_recent", idle, "workspace_tmp", name=name)
                continue
            item = {"path": path, "partition": partition, "ttl_hours": ttl_hours, "idle_hours": round(idle, 2),
                    "source": "workspace_tmp", "op": "unseal_rm", "allowed_root": root}
            add_candidate(s, "action5_completed_cleanup", item, live, env, budget, "shared", max_remove)


def run_cleanup(args, env):
    live = bool(args.live)
    completed_ttl = getattr(args, "completed_ttl_hours", GRACE_WORKTREE_H)
    s = empty_summary(live, args.review_ttl_hours, args.general_ttl_hours, args.max_remove, completed_ttl)
    orca = env["ORCA_CLI_COMMAND"]
    loaded, err = load_orca_state(orca, env)
    if err:
        s["ok"] = False
        s["errors"].append(err)
        return s
    wl, ps_rows, repos = loaded
    duplicates = detect_duplicate_repos(repos, env)
    duplicate_repo_ids = set(duplicates)
    ps_by_id = {str(p.get("worktreeId")): p for p in ps_rows if isinstance(p, dict)}
    repos_by_id = {str(r.get("id")): r for r in repos if isinstance(r, dict)}
    wl_by_repo, ps_by_repo = {}, {}
    for wt in wl:
        if isinstance(wt, dict):
            wl_by_repo.setdefault(str(wt.get("repoId") or ""), []).append(wt)
    for ps in ps_rows:
        if isinstance(ps, dict):
            ps_by_repo.setdefault(str(ps.get("repoId") or ""), []).append(ps)
    extra_roots = []
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        repo_path = str(repo.get("path") or "")
        if not repo_path:
            continue
        real = _real(repo_path)
        if _in_tmp_or_chat_scratch(real):
            continue
        extra_roots.append(real)
    extra_roots = list(dict.fromkeys(extra_roots))
    global _LOCKED_WT_PATHS, _WORKTREE_PATHS; _WORKTREE_PATHS, _LOCKED_WT_PATHS = _worktree_protection_sets(env, wl); _load_completion_maps()
    now_ms, budget = int(time.time() * 1000), {"shared": 0, "action4": 0, "action5": 0}
    metadata = load_worktree_dispatch_metadata(env)
    process_orca_worktrees(
        s, wl, ps_by_id, repos_by_id, env, orca, now_ms,
        args.review_ttl_hours, args.general_ttl_hours, args.max_remove, live, budget, extra_roots,
        completed_ttl=completed_ttl, duplicate_repo_ids=duplicate_repo_ids, metadata=metadata,
    )
    wl_paths = {_real(str(w.get("path") or "")) for w in wl if isinstance(w, dict)}
    active_paths = {_real(str(w.get("path") or "")) for w in wl if isinstance(w, dict) and w.get("path") and (w.get("isActive") or w.get("isPinned") or wl_guard_reason(w, ps_by_id.get(str(w.get("id") or ""))))}
    process_native_repos(
        s, wl_paths, env, now_ms, args.review_ttl_hours, args.max_remove, live, budget,
        general_ttl=args.general_ttl_hours, extra_roots=extra_roots, active_paths=active_paths,
        completed_ttl=completed_ttl, metadata=metadata,
    )
    process_completed_cleanup(s, wl, ps_by_id, repos_by_id, env, orca, now_ms, live, budget, extra_roots)
    process_duplicate_repos(
        s, duplicates, wl_by_repo, ps_by_repo, env, orca, live, budget, args.max_remove,
    )
    process_zombie_repos(
        s, repos, wl_by_repo, ps_by_repo, env, orca, now_ms,
        args.review_ttl_hours, args.max_remove, live, budget, extra_roots,
    )
    process_workspace_tmp_cleanup(
        s, env, now_ms, live, budget, args.max_remove, extra_roots, active_paths,
    )
    s["ok"] = not s["errors"]
    s["protected_reasons"] = dict(sorted(Counter(r["reason"] for r in s["protected_active_or_recent"]).items()))
    return s


def has_activity(s):
    if any(v for a in s["actions"].values() for v in a.values()):
        return True
    return any(s[k] for k in ("skipped_dirty", "skipped_unreachable_detached", "skipped_missing", "skipped_other"))


def format_line(s):
    short = {"action1_git_worktree": "act1", "action2_workspace_metadata": "act2", "action3a_prune": "act3a",
             "action3b_scratch_worktree": "act3b", "action4_repo_hide": "act4", "action5_completed_cleanup": "act5"}
    parts = [f"[{s['generated_at']}] [cron_cleanup_worktrees] mode={s['mode']} ok={str(s['ok']).lower()}",
             f"locked={str(s['skipped_locked']).lower()}"]
    for key, label in short.items():
        act = (s.get("actions") or {}).get(key) or {}
        counts = "/".join(f"{k[:4]}{len(act.get(k) or [])}" for k in ("planned", "done", "failed", "deferred_max_remove"))
        parts.append(label + "=" + counts)
    parts += [f"{k}={len(s.get(k) or [])}" for k in ("skipped_dirty", "skipped_unreachable_detached", "skipped_missing", "skipped_other", "protected_active_or_recent", "protected_paired_device")]
    if s.get("errors"):
        parts.append(f"errors={len(s['errors'])}")
    return " ".join(parts)


def append_log(path, line):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


def write_state_atomic(path, obj):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cron-cleanup-worktrees.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


CLI_HELP_TARGETS = {
    "cli-tool": "ci-platform mr get|ci-platform mr status|ci-platform mr close|ci-platform mr comment|ci-platform mr list|ci-platform pipeline runs get|pipeline pipeline-run list|lg-admin torch release package get|scm repo version get".split("|"),
    "orca": "orchestration send|orchestration worker-start|bot item|bot item set|bot chats".split("|"),
    "admin-cli": "serving quota query|serving scale|perf_platform engine-job|perf_platform open-perf|oneop ticket".split("|"),
    "perf_platform-cli": "perf-task list|perf-task get|perf-task compare|runtime get".split("|"),
    "tool-a": "serving deployment list|serving deployment get|job list|code compile".split("|"),
}
_CLI_VERSION_ARGS = {"cli-tool": ("--version",), "orca": ("--version",), "admin-cli": ("version",), "perf_platform-cli": ("version",), "tool-a": ("--version",)}
_CLI_TIMEOUTS = {"default": 60.0, "cli-tool": 120.0, "skill": 30.0}
_UPGRADE_TOOLS = ("admin-cli", "cli-tool", "perf_platform-cli", "tool-a")
# cli-tool uses an npm global replacement with a second-level window (not a Go single-inode atomic rename); the 24h throttle limits exposure.
_UPGRADE_SPECS = {
    "admin-cli": (None, ("upgrade",), "admin"),
    "cli-tool": (("self", "update", "--check"), ("self", "update"), "cli-tool"),
    "perf_platform-cli": (("upgrade", "--dry-run"), ("upgrade",), "none"),
    "tool-a": (("upgrade", "--check"), ("upgrade",), "none"),
}
_RECORD_KEYS = ("last_attempt_ts", "last_status", "prev_version", "curr_version", "skill_sync", "error")

def _cli_ctx(env, cache_dir=None):
    env = dict(os.environ if env is None else env); home = os.path.expanduser(str(env.get("HOME") or HOME)); env["HOME"] = home
    orca_root = os.path.abspath(str(env.get("ORCA_ROOT") or ORCA_ROOT))
    extra = [os.path.join(home, ".local", "bin"), os.path.join(home, ".local", "lib", "node", "bin"), "/usr/local/bin", os.path.join(orca_root, "cli", "bin")]
    env["PATH"] = os.pathsep.join(dict.fromkeys(extra + [p for p in str(env.get("PATH") or "").split(os.pathsep) if p]))
    raw = str(cache_dir or env.get("CLI_HELP_CACHE_DIR") or "~/.orca/state/cli-help-cache")
    if raw == "~" or raw.startswith("~/"): raw = os.path.join(home, raw[2:])
    return env, os.path.abspath(os.path.expanduser(raw))

def _cli_run(argv, env, timeout):
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=float(timeout), env=env)
        return p.returncode, p.stdout or "", p.stderr or "", ""
    except subprocess.TimeoutExpired: return None, "", "", "timeout"
    except Exception as exc: return None, "", "", f"{type(exc).__name__}: {exc}"

def _cli_version(tool, binary, env):
    rc, out, _err, failure = _cli_run([binary, *(_CLI_VERSION_ARGS.get(tool) or ("--version",))], env, _CLI_TIMEOUTS.get(tool, _CLI_TIMEOUTS["default"]))
    if failure: return "", failure
    if rc != 0: return "", f"rc={rc}"
    try:
        doc = json.loads(out)
        if isinstance(doc, dict) and isinstance(doc.get("version"), str) and doc["version"].strip(): return doc["version"].strip(), ""
    except Exception: pass
    line = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    return (line, "") if line else ("", "empty_version")

def _upgrade_record(status, ts=None, prev=None, curr=None, skill_sync=None, error="", **extra):
    rec = {"last_attempt_ts": ts, "last_status": status, "prev_version": prev, "curr_version": curr, "skill_sync": skill_sync, "error": error or ""}
    rec.update(extra); return rec

def _emit_upgrade(level, tool, rec):
    print(f"[cli-auto-upgrade] {level} " + json.dumps({"tool": tool, **rec}, ensure_ascii=False, sort_keys=True), file=sys.stderr)

def _upgrade_throttled(rec, now, interval_hours, force, env):
    if force: return False
    raw = env.get("CLI_UPGRADE_INTERVAL_HOURS") if interval_hours is None else interval_hours
    try: interval = 24.0 if raw is None or str(raw).strip() == "" else float(raw)
    except (TypeError, ValueError): interval = 24.0
    if interval <= 0: return False
    try: last = float(rec.get("last_attempt_ts"))
    except (TypeError, ValueError): return False
    return last > 0 and 0 <= now - last < interval * 3600.0

def _skill_version(skill_dir):
    try:
        with open(os.path.join(skill_dir, "SKILL.md"), encoding="utf-8") as fh: lines = fh.read().splitlines()
    except OSError: return ""
    if not lines or lines[0].strip() != "---": return ""
    for line in lines[1:]:
        if line.strip() == "---": break
        key, sep, val = line.partition(":")
        if sep and key.strip() == "version": return val.strip().strip("'\"")
    return ""

def _git_dirty(path, env):
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=float(_CLI_TIMEOUTS["default"]), env=env)
        if p.returncode != 0 or (p.stdout or "").strip() != "true": return False
        q = subprocess.run(["git", "-C", path, "status", "--porcelain"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=float(_CLI_TIMEOUTS["default"]), env=env)
        return q.returncode != 0 or bool((q.stdout or "").strip())
    except Exception: return True

def _sync_admin_skill(binary, env, binary_version, upgrade_ok):
    skill_path = os.path.join(env["HOME"], ".claude", "skills", "admin-cli-test")
    if not os.path.lexists(skill_path): return "skipped_missing", ""
    real_dir = os.path.realpath(skill_path) if os.path.islink(skill_path) else skill_path
    if not os.path.isdir(real_dir): return "skipped_missing_target", f"skill dir missing: {skill_path}"
    skill_ver = _skill_version(real_dir)
    if not upgrade_ok and not (skill_ver and binary_version and skill_ver != binary_version): return "skipped_current", ""
    skill_env = env
    if os.path.islink(skill_path):
        if _git_dirty(real_dir, env): return "skipped_dirty_repo", f"skill repo dirty: {real_dir}"
        skill_env = {**env, "ADMIN_CLI_SKILL_DIR": real_dir}
    rc, out, err, failure = _cli_run([binary, "skill", "upgrade"], skill_env, _CLI_TIMEOUTS["skill"])
    if failure: return "failed", f"skill upgrade {failure}"
    if rc != 0: return "failed", f"skill upgrade rc={rc}: {(err or out).strip()[:160]}"
    return "ok", ""

def _upgrade_one(tool, live, env, now):
    dry_args, live_args, skill_mode = _UPGRADE_SPECS[tool]
    skill_init = "not_applicable" if skill_mode == "none" else "not_run"
    binary = shutil.which(tool, path=env["PATH"])
    if not binary: return _upgrade_record("missing", ts=now if live else None, skill_sync=skill_init, error="binary not found")
    prev, ver_err = _cli_version(tool, binary, env); timeout = _CLI_TIMEOUTS.get(tool, _CLI_TIMEOUTS["default"])
    if not live:
        if tool == "admin-cli":
            try:
                with open(os.path.join(env["HOME"], ".config", "admin-cli", "upgrade_check.json"), encoding="utf-8") as fh: chk = json.load(fh)
                if not isinstance(chk, dict): chk, chk_err = {}, "upgrade_check invalid"
                else: chk_err = ""
            except Exception as exc: chk, chk_err = {}, f"upgrade_check unavailable: {type(exc).__name__}"
            return _upgrade_record("dry_run", prev=prev or None, curr=prev or None, skill_sync=skill_init, error=chk_err, latest_version=chk.get("latest_version"), newer_available=chk.get("newer_available"))
        rc, out, err, failure = _cli_run([binary, *dry_args], env, timeout)
        status = "timeout" if failure == "timeout" else ("error" if failure else ("failed" if rc != 0 else "dry_run"))
        error = f"dry-run check {failure}" if failure else (f"dry-run check rc={rc}: {(err or out).strip()[:160]}" if rc != 0 else "")
        detail = next((ln.strip() for ln in out.splitlines() if ln.strip()), "") if not failure and rc == 0 else ""
        return _upgrade_record(status, prev=prev or None, curr=prev or None, skill_sync=skill_init, error=error, detail=detail[:160])
    if ver_err: return _upgrade_record("timeout" if ver_err == "timeout" else "error", ts=now, skill_sync=skill_init, error=f"version probe: {ver_err}")
    if skill_mode == "admin":
        # Isolate upgrade's automatic post-install skill deploy; _sync_admin_skill owns skill policy.
        with tempfile.TemporaryDirectory(prefix="cli-skill-") as tmp_skill:
            rc, out, err, failure = _cli_run([binary, *live_args], {**env, "ADMIN_CLI_SKILL_DIR": tmp_skill}, timeout)
    else:
        rc, out, err, failure = _cli_run([binary, *live_args], env, timeout)
    upgrade_ok = not failure and rc == 0
    after, after_err = (_cli_version(tool, binary, env) if upgrade_ok else ("", ""))
    curr = after or prev or None
    status = "upgraded" if after and prev and after != prev else ("up_to_date" if after and prev else "ok")
    errors, skill_sync = [], skill_init
    if failure:
        status = "timeout" if failure == "timeout" else "error"; errors.append(f"upgrade: {failure}")
    elif rc != 0:
        status = "failed"; detail = (err or out or "").strip()[:160]; errors.append(f"upgrade rc={rc}" + (f": {detail}" if detail else ""))
    if after_err:
        errors.append(f"after_version: {after_err}")
        if upgrade_ok: status = "timeout" if after_err == "timeout" else "error"
    if skill_mode == "admin":
        skill_sync, skill_err = _sync_admin_skill(binary, env, after or prev or "", upgrade_ok)
        if skill_err: errors.append(skill_err)
    elif skill_mode == "cli-tool":
        if upgrade_ok and after and after != prev:
            rc2, out2, err2, failure2 = _cli_run([binary, "self", "skill", "update", "-g", "--quiet"], env, _CLI_TIMEOUTS["skill"])
            if failure2: skill_sync, skill_err = "failed", f"skill update {failure2}"
            elif rc2 != 0: skill_sync, skill_err = "failed", f"skill update rc={rc2}: {(err2 or out2).strip()[:160]}"
            else: skill_sync, skill_err = "ok", ""
            if skill_err: errors.append(skill_err)
        else: skill_sync = "skipped_unchanged"
    return _upgrade_record(status, ts=now, prev=prev or None, curr=curr, skill_sync=skill_sync, error="; ".join(errors))

def _auto_upgrade_dev_clis(live, cache_dir=None, env=None, interval_hours=None, force=False):
    env, cdir = _cli_ctx(env, cache_dir)
    summary = {"mode": "live" if live else "dry-run", "locked": False, "results": {}}
    try:
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, ".cli-upgrade.lock"), "a+", encoding="utf-8") as lock_fp:
            try: fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                summary["locked"] = True; _emit_upgrade("WARN", "lock", {"last_status": "skipped_locked", "error": "cli upgrade lock busy"}); return summary
            state_path = os.path.join(cdir, "upgrade-state.json")
            try:
                with open(state_path, encoding="utf-8") as fh: raw = json.load(fh)
                state = raw if isinstance(raw, dict) else {}
            except Exception: state = {}
            now = time.time()
            for tool in _UPGRADE_TOOLS:
                old = state.get(tool) if isinstance(state.get(tool), dict) else {}
                if _upgrade_throttled(old, now, interval_hours, force, env):
                    rec = {k: old.get(k) for k in _RECORD_KEYS}; rec["last_status"] = "skipped_throttled"; rec["error"] = rec.get("error") or ""
                    if live: state[tool] = rec
                    summary["results"][tool] = rec; _emit_upgrade("DRY-RUN" if not live else "LIVE", tool, rec); continue
                try: rec = _upgrade_one(tool, live, env, now)
                except Exception as exc: rec = _upgrade_record("error", ts=now if live else None, error=f"{type(exc).__name__}: {exc}")
                if live: state[tool] = {k: rec.get(k) for k in _RECORD_KEYS}
                summary["results"][tool] = rec
                bad = rec.get("last_status") in ("missing", "timeout", "failed", "error") or rec.get("skill_sync") in ("failed", "skipped_dirty_repo", "skipped_missing_target") or bool(rec.get("error"))
                _emit_upgrade("WARN" if bad else ("DRY-RUN" if not live else "LIVE"), tool, rec)
            if live:
                try: write_state_atomic(state_path, state)
                except Exception as exc: _emit_upgrade("WARN", "state", {"last_status": "state_write_failed", "error": f"{type(exc).__name__}: {exc}"})
    except Exception as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"; _emit_upgrade("WARN", "auto_upgrade", {"last_status": "error", "error": summary["error"]})
    return summary

def _refresh_cli_help_cache(live, cache_dir=None, env=None):
    env, cdir = _cli_ctx(env, cache_dir); vpath = os.path.join(cdir, "versions.json")
    try:
        with open(vpath, encoding="utf-8") as fh: versions = json.load(fh)
        versions = versions if isinstance(versions, dict) else {}
    except Exception: versions = {}
    def _run(argv, timeout=10):
        rc, out, err, failure = _cli_run(argv, env, timeout)
        return (-1, failure) if failure else (rc, out.strip() or err.strip())
    def _atomic(path, text):
        d = os.path.dirname(path) or "."; os.makedirs(d, exist_ok=True); fd, tmp = tempfile.mkstemp(prefix=".cli-help-", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh: fh.write(text)
            os.replace(tmp, path)
        except Exception: os.path.exists(tmp) and os.unlink(tmp); raise
    pending, refreshed = [], []
    for tool, subs in CLI_HELP_TARGETS.items():
        name = (env.get("ORCA_CLI_COMMAND") or "orca") if tool == "orca" else tool; binary = shutil.which(name, path=env["PATH"])
        if not binary: print(f"[cli-help-cache] WARN {tool}: unavailable ({name}, rc=-1)", file=sys.stderr); continue
        ver, ver_err = _cli_version(tool, binary, env)
        if not ver: print(f"[cli-help-cache] WARN {tool}: unavailable ({name}, {ver_err})", file=sys.stderr); continue
        if versions.get(tool) != ver or any(not os.path.isfile(f) or os.path.getsize(f) <= 0 for f in (os.path.join(cdir, f"{tool}__{'_'.join(s.split())}.txt") for s in subs)): pending.append((tool, binary, ver, subs))
    if not pending: return {"refreshed": [], "pending": []}
    if not live: print("[cli-help-cache] DRY-RUN would refresh: " + ", ".join(f"{t}={v}" for t, _, v, _ in pending), file=sys.stderr); return {"refreshed": [], "pending": [p[0] for p in pending]}
    def _cache_one(tool, binary, sub):
        rc, out = _run([binary, *sub.split(), "--help"], timeout=float(_CLI_TIMEOUTS.get(tool, _CLI_TIMEOUTS["default"])))
        if rc != 0 or not out: print(f"[cli-help-cache] WARN {tool} {sub}: rc={rc} empty={not out}", file=sys.stderr); return False
        try: _atomic(os.path.join(cdir, f"{tool}__{'_'.join(sub.split())}.txt"), out); return True
        except Exception as exc: print(f"[cli-help-cache] WARN {tool} {sub}: write failed: {exc}", file=sys.stderr); return False
    for tool, binary, ver, subs in pending:
        if all([_cache_one(tool, binary, sub) for sub in subs]): versions[tool] = ver; refreshed.append(tool)
    try: _atomic(vpath, json.dumps(versions, ensure_ascii=False, indent=2))
    except Exception as exc: print(f"[cli-help-cache] WARN versions.json write failed: {exc}", file=sys.stderr)
    return {"refreshed": refreshed, "pending": [t for t, *_ in pending if t not in refreshed]}

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument("--live", action="store_true", help="Execute cleanup")
    ap.add_argument("--review-ttl-hours", type=float, default=2.0)
    ap.add_argument("--completed-ttl-hours", type=float, default=GRACE_WORKTREE_H)
    ap.add_argument("--general-ttl-hours", type=float, default=24.0)
    ap.add_argument("--max-remove", type=int, default=200, help="Max removals per group (0 = unlimited)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    ap.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    ap.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    ap.add_argument("--cli-upgrade-interval-hours", type=float, default=None)
    ap.add_argument("--force-cli-upgrade", action="store_true")
    args = ap.parse_args()
    if args.review_ttl_hours < 0 or args.completed_ttl_hours < 0 or args.general_ttl_hours < args.review_ttl_hours or args.max_remove < 0:
        ap.error("TTL hours must be >= 0, general >= review, and --max-remove >= 0")
    live, env = bool(args.live), build_env()
    os.makedirs(os.path.dirname(args.lock_file) or "/tmp", exist_ok=True)
    with open(args.lock_file, "a+", encoding="utf-8") as lock_fp:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            s = empty_summary(live, args.review_ttl_hours, args.general_ttl_hours, args.max_remove, args.completed_ttl_hours)
            s["skipped_locked"] = True
            line = format_line(s)
            print(json.dumps(s, ensure_ascii=False, indent=2) if args.json else line)
            if live:
                append_log(args.log_file, line)
            return 0
        try: _auto_upgrade_dev_clis(live, env=env, interval_hours=args.cli_upgrade_interval_hours, force=args.force_cli_upgrade)
        except Exception as exc: print(f"[cli-auto-upgrade] WARN {type(exc).__name__}: {exc}", file=sys.stderr)
        try: _refresh_cli_help_cache(live, env=env)
        except Exception as exc: print(f"[cli-help-cache] WARN {type(exc).__name__}: {exc}", file=sys.stderr)
        try:
            s = run_cleanup(args, env)
        except Exception as exc:
            s = empty_summary(live, args.review_ttl_hours, args.general_ttl_hours, args.max_remove, args.completed_ttl_hours)
            s["ok"] = False
            s["errors"].append(f"fatal: {exc}")
        if live:
            try:
                write_state_atomic(args.state_file, s)
            except Exception as exc:
                s["ok"] = False
                s["errors"].append(f"state_write_failed: {exc}")
        line = format_line(s)
        if args.json:
            print(json.dumps(s, ensure_ascii=False, indent=2))
        elif has_activity(s) or not live or not s["ok"]:
            print(line)
        if live and (has_activity(s) or not s["ok"]):
            append_log(args.log_file, line)
        return 0 if s["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
