#!/usr/bin/env python3
"""Public-safety audit for this repository.

Two-layer rule design:
  1. Generic built-in rules hard-coded in this tracked script. They MUST NOT
     contain real company names, personal identifiers, or private terms.
  2. Optional private rules loaded from a gitignored local file
     (`.safety-rules.local.json` by default, or `--rules PATH`). Private terms
     never belong in tracked files.

The audit checks:
  * tracked files (default), staged files (`--staged`), or explicit paths (`--path`);
  * commit author/committer names and emails in `git log --all`, excluding
    local `refs/orca/checkpoints/*` refs as scan starting points;
  * effective `git config user.name` / `git config user.email`.

Exit codes:
  0  no findings
  1  at least one finding
  2  usage or configuration error (e.g. missing rules file with --require-local-rules)
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCAL_RULES = REPO_ROOT / ".safety-rules.local.json"
SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".pytest_cache"}
SKIP_PATH_NAMES = {".safety-rules.local.json", "sync.config.local.json"}
MAX_SNIPPET = 160
TEXT_DECODE_LIMIT = 8 * 1024 * 1024

# Usernames in home paths that are clearly documentation placeholders.
ALLOWED_HOME_USERS = {
    "user", "users", "username", "your-user", "your_user", "yourname", "your-name",
    "your_name", "example", "alice", "bob", "me", "you", "placeholder", "xxx",
}

PLACEHOLDER_RE = re.compile(
    r"(?i)(?:your|example|placeholder|change[_-]?me|replace[_-]?me|dummy|fake|sample|redacted|todo|xxx|insert)"
)

# ---------------------------------------------------------------------------
# Generic built-in rules (must stay free of private identifiers)
# ---------------------------------------------------------------------------

BUILTIN_RULES = [
    {
        "name": "private-key-header",
        "regex": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    },
    {
        "name": "secret-assignment",
        "regex": (
            r"(?ix)(?<![A-Za-z0-9_])"
            r"(?P<key>(?:[A-Za-z0-9]+[_-])*"
            r"(?:api[_-]?key|auth[_-]?token|access[_-]?token|secret[_-]?key|"
            r"client[_-]?secret|private[_-]?key|password|passwd|token))"
            r"[\"']?\s*[:=]\s*[\"']?(?P<val>[A-Za-z0-9_\-./+=]{16,})"
        ),
        "exempt_group": "val",
        "secret": True,
    },
    {
        "name": "openai-style-key",
        "regex": r"\bsk-[A-Za-z0-9_-]{20,}\b",
        "secret": True,
    },
    {
        "name": "github-token",
        "regex": r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b",
        "secret": True,
    },
    {
        "name": "slack-token",
        "regex": r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
        "secret": True,
    },
    {
        "name": "aws-access-key",
        "regex": r"\bAKIA[0-9A-Z]{16}\b",
        "secret": True,
    },
    {
        "name": "bearer-token",
        "regex": r"\bBearer\s+(?P<secret>[A-Za-z0-9._~+/=-]{20,})\b",
        "exempt_group": "secret",
        "secret": True,
    },
    {
        "name": "webhook-url",
        "regex": r"https://[A-Za-z0-9.-]+/(?:[A-Za-z0-9_-]+/)*(?:webhook|hooks|hook)/[A-Za-z0-9_/-]{16,}",
        "secret": True,
    },
    {
        "name": "url-credentials",
        "regex": r"https?://[^/\s:@]+:[^/\s@]+@",
    },
    {
        "name": "private-ipv4",
        "regex": r"\b(?:10(?:\.\d{1,3}){3}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|192\.168(?:\.\d{1,3}){2})\b",
    },
    {
        "name": "personal-home-path-unix",
        "regex": r"/(?:home|Users)/(?P<user>[A-Za-z0-9._-]+)/",
        "exempt_group": "user",
        "home_user": True,
    },
    {
        "name": "personal-home-path-wsl",
        "regex": r"/mnt/[A-Za-z]/Users/(?P<user>[A-Za-z0-9._-]+)/",
        "exempt_group": "user",
        "home_user": True,
    },
    {
        "name": "personal-home-path-windows",
        "regex": r"[A-Za-z]:[\\/]+Users[\\/]+(?P<user>[A-Za-z0-9._ -]+)",
        "exempt_group": "user",
        "home_user": True,
    },
    {
        "name": "im-chat-id",
        "regex": r"\b(?:oc|om|cli)_[0-9a-zA-Z]{8,}\b",
    },
    {
        "name": "internal-domain-suffix",
        "regex": r"(?<![A-Za-z0-9_.-])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.(?:internal|corp|intranet|lan|local|localdomain)\b(?!\.[A-Za-z0-9])",
        "flags": "i",
    },
]


class Rule:
    def __init__(self, name, regex, *, source="builtin", secret=False, exempt_group=None,
                 home_user=False):
        self.name = name
        self.regex = regex
        self.source = source
        self.secret = secret
        self.exempt_group = exempt_group
        self.home_user = home_user

    def compile(self):
        flags = getattr(self.regex, "flags", 0)
        pattern = self.regex if isinstance(self.regex, str) else self.regex.pattern
        return re.compile(pattern, flags)

    def is_exempt(self, match):
        if self.secret:
            group_name = self.exempt_group or 0
            try:
                value = match.group(group_name) or ""
            except (IndexError, KeyError):
                value = match.group(0)
            if PLACEHOLDER_RE.search(value):
                return True
        if self.home_user:
            group_name = self.exempt_group or 0
            try:
                user = (match.group(group_name) or "").lower()
            except (IndexError, KeyError):
                user = ""
            if user in ALLOWED_HOME_USERS:
                return True
        return False


def compile_builtin_rules():
    compiled = []
    for spec in BUILTIN_RULES:
        flags = re.IGNORECASE if "i" in spec.get("flags", "") else 0
        regex = re.compile(spec["regex"], flags)
        compiled.append(Rule(
            spec["name"], regex, source="builtin",
            secret=bool(spec.get("secret")),
            exempt_group=spec.get("exempt_group"),
            home_user=bool(spec.get("home_user")),
        ))
    return compiled


def _parse_flags(value):
    flags = 0
    for ch in str(value or ""):
        if ch == "i":
            flags |= re.IGNORECASE
        elif ch == "m":
            flags |= re.MULTILINE
        elif ch == "s":
            flags |= re.DOTALL
        elif ch in ("", "g"):
            continue
        else:
            raise ValueError(f"unsupported regex flag: {ch!r}")
    return flags


def load_local_rules(path: Path):
    """Load literals, regexes and git identity policy from a local JSON file."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"ERROR: cannot read rules file {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"ERROR: rules file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"ERROR: rules file {path} must contain a JSON object")

    rules = []
    for index, entry in enumerate(data.get("literals") or []):
        if isinstance(entry, str):
            entry = {"value": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("value"), str) or not entry["value"]:
            raise SystemExit(f"ERROR: invalid literal rule at index {index} in {path}")
        name = str(entry.get("name") or f"local-literal-{index + 1}")
        value = entry["value"]
        pattern = re.escape(value)
        if entry.get("wordBoundary"):
            pattern = rf"\b{pattern}\b"
        flags = 0 if entry.get("caseSensitive") else re.IGNORECASE
        try:
            regex = re.compile(pattern, flags)
        except re.error as exc:
            raise SystemExit(f"ERROR: invalid literal rule {name!r}: {exc}") from exc
        rules.append(Rule(name, regex, source="local"))

    for index, entry in enumerate(data.get("regexes") or []):
        if not isinstance(entry, dict) or not isinstance(entry.get("pattern"), str):
            raise SystemExit(f"ERROR: invalid regex rule at index {index} in {path}")
        name = str(entry.get("name") or f"local-regex-{index + 1}")
        try:
            regex = re.compile(entry["pattern"], _parse_flags(entry.get("flags", "")))
        except (re.error, ValueError) as exc:
            raise SystemExit(f"ERROR: invalid regex rule {name!r}: {exc}") from exc
        rules.append(Rule(name, regex, source="local"))

    identity_cfg = data.get("git_identity_rules") or {}
    if not isinstance(identity_cfg, dict):
        raise SystemExit(f"ERROR: git_identity_rules must be an object in {path}")
    blocked_patterns = []
    for key in ("blocked_name_patterns", "blocked_email_patterns"):
        for index, entry in enumerate(identity_cfg.get(key) or []):
            if not isinstance(entry, dict) or not isinstance(entry.get("pattern"), str):
                raise SystemExit(f"ERROR: invalid {key} entry at index {index} in {path}")
            name = str(entry.get("name") or f"local-git-{key}-{index + 1}")
            try:
                regex = re.compile(entry["pattern"], _parse_flags(entry.get("flags", "")))
            except (re.error, ValueError) as exc:
                raise SystemExit(f"ERROR: invalid git identity pattern {name!r}: {exc}") from exc
            blocked_patterns.append(Rule(name, regex, source="local-git-identity"))

    return rules, identity_cfg, blocked_patterns


# ---------------------------------------------------------------------------
# File scanning
# ---------------------------------------------------------------------------


def run_git(repo: Path, *args, timeout=30):
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def find_git_root(start: Path):
    if not start.exists():
        return None
    here = start if start.is_dir() else start.parent
    proc = run_git(here, "rev-parse", "--show-toplevel")
    if proc is None or proc.returncode != 0:
        return None
    text = proc.stdout.decode("utf-8", "replace").strip()
    return Path(text) if text else None


def walk_paths(paths):
    """Yield (display_path, absolute_path) for --path targets."""
    for raw in paths:
        target = Path(raw).expanduser().resolve()
        if target.is_file():
            yield target.name, target
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
                for filename in sorted(filenames):
                    if filename in SKIP_PATH_NAMES:
                        continue
                    file_path = Path(dirpath) / filename
                    if file_path.is_symlink():
                        continue
                    rel = file_path.relative_to(target).as_posix()
                    yield rel, file_path
        else:
            raise SystemExit(f"ERROR: path does not exist: {raw}")


def collect_repo_files(repo_root: Path, staged: bool):
    """Return list of (display_path, bytes_loader)."""
    entries = []
    if staged:
        proc = run_git(repo_root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
        if proc is None or proc.returncode != 0:
            raise SystemExit("ERROR: failed to list staged files via git")
        names = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
        for rel in names:
            blob = run_git(repo_root, "show", f":{rel}")
            if blob is None or blob.returncode != 0:
                raise SystemExit(f"ERROR: failed to read staged file {rel}")
            entries.append((rel, blob.stdout))
        return entries

    proc = run_git(repo_root, "ls-files", "-z")
    if proc is None or proc.returncode != 0:
        raise SystemExit("ERROR: failed to list tracked files via git; use --path for non-git directories")
    names = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    for rel in names:
        if rel in SKIP_PATH_NAMES:
            continue
        full = repo_root / rel
        try:
            entries.append((rel, full.read_bytes()))
        except OSError:
            blob = run_git(repo_root, "show", f":{rel}")
            if blob is not None and blob.returncode == 0:
                entries.append((rel, blob.stdout))
    return entries


def read_file_bytes(path: Path):
    return path.read_bytes()


def is_binary(data: bytes):
    return b"\x00" in data[:8192]


def scan_text(text: str, rules, rel_path: str, counter: Counter):
    findings = []
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for rule in rules:
            for match in rule.regex.finditer(line):
                if rule.is_exempt(match):
                    continue
                snippet = match.group(0).strip()
                if len(snippet) > MAX_SNIPPET:
                    snippet = snippet[:MAX_SNIPPET - 1] + "…"
                findings.append((rel_path, lineno, rule.name, snippet))
                counter[rule.name] += 1
    return findings


def scan_bytes(label: str, data: bytes, rules, counter: Counter):
    if is_binary(data):
        return [], True
    text = data.decode("utf-8", errors="replace")
    return scan_text(text, rules, label, counter), False


def check_syntax(entries):
    """Validate Python/JSON/MJS syntax without writing bytecode into the repo."""
    findings = []
    def add(rel, exc, kind):
        findings.append((rel, getattr(exc, "lineno", 0) or 0, kind,
                         f"{type(exc).__name__}: {getattr(exc, 'msg', exc)}"))
    with tempfile.TemporaryDirectory(prefix="audit-syntax-") as tmp:
        tmp, node = Path(tmp), shutil.which("node")
        for rel, data in entries:
            suffix = Path(rel).suffix
            if suffix == ".py":
                src = tmp / "s.py"; src.write_bytes(data)
                try:
                    py_compile.compile(str(src), cfile=str(tmp / "s.pyc"), dfile=rel, doraise=True)
                except py_compile.PyCompileError as exc:
                    add(rel, exc.exc_value, "python-syntax")
            elif suffix == ".json":
                try:
                    json.load(io.BytesIO(data))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    add(rel, exc, "json-syntax")
            elif suffix == ".mjs" and node:
                src = tmp / "s.mjs"; src.write_bytes(data)
                proc = subprocess.run([node, "--check", str(src)], capture_output=True)
                if proc.returncode:
                    text = proc.stderr.decode("utf-8", "replace").replace(str(src), rel)
                    hit = re.search(rf"{re.escape(rel)}:(\d+)", text)
                    findings.append((rel, int(hit.group(1)) if hit else 0, "mjs-syntax",
                                     " ".join(text.split())[:MAX_SNIPPET] or "node --check failed"))
    return findings


# ---------------------------------------------------------------------------
# Git identity checks
# ---------------------------------------------------------------------------


def check_identity_value(kind, value, *, scope, repo_root, rules, blocked, identity_cfg, counter):
    findings = []
    if not value:
        return findings
    allowed_key = "allowed_names" if kind == "name" else "allowed_emails"
    allowed = {str(v).lower() for v in (identity_cfg.get(allowed_key) or [])}
    allowed_lists_configured = bool(identity_cfg.get("allowed_names") or identity_cfg.get("allowed_emails"))
    is_allowed = value.lower() in allowed

    # Allowed exact personal identities skip content-rule failures.
    if not is_allowed:
        for rule in rules + blocked:
            for match in rule.regex.finditer(value):
                if rule.is_exempt(match):
                    continue
                findings.append(("git-identity", scope, rule.name, value))
                counter[rule.name] += 1
        if allowed_lists_configured and allowed:
            findings.append(("git-identity", scope, "git-identity-not-allowed", value))
            counter["git-identity-not-allowed"] += 1
    return findings


def check_git_identity(repo_root: Path, rules, blocked, identity_cfg, counter):
    findings = []
    scope_repo = str(repo_root)

    # 1) Effective git config identity (pre-commit guard).
    for key, kind in (("user.name", "name"), ("user.email", "email")):
        proc = run_git(repo_root, "config", "--get", key)
        value = proc.stdout.decode("utf-8", "replace").strip() if proc and proc.returncode == 0 else ""
        if not value:
            findings.append(("git-identity", f"{scope_repo} config {key}", "git-identity-missing", "(empty)"))
            counter["git-identity-missing"] += 1
            continue
        findings.extend(check_identity_value(
            kind, value, scope=f"{scope_repo} config {key}", repo_root=repo_root,
            rules=rules, blocked=blocked, identity_cfg=identity_cfg, counter=counter,
        ))

    # 2) All commit identities in history. Local Orca checkpoint refs are only
    #    excluded as scan starting points; commits reachable from any other ref
    #    or HEAD remain audited.
    proc = run_git(
        repo_root, "log", "--exclude=refs/orca/checkpoints/*", "--all",
        "--format=%H%x09%an%x09%ae%x09%cn%x09%ce",
    )
    commits = []
    if proc is None or proc.returncode != 0:
        detail = "git log failed" if proc is None else f"git log failed (rc={proc.returncode})"
        findings.append(("git-identity", f"{scope_repo} commit history", "git-log-failed", detail))
        counter["git-log-failed"] += 1
        return findings, 0
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[0]:
            commits.append(parts)

    for sha, author_name, author_email, committer_name, committer_email in commits:
        short = sha[:12]
        for label, kind, value in (
            ("author name", "name", author_name),
            ("author email", "email", author_email),
            ("committer name", "name", committer_name),
            ("committer email", "email", committer_email),
        ):
            findings.extend(check_identity_value(
                kind, value, scope=f"commit {short} {label}", repo_root=repo_root,
                rules=rules, blocked=blocked, identity_cfg=identity_cfg, counter=counter,
            ))
    return findings, len(commits)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(description="Audit repository contents and git identities for public release.")
    parser.add_argument("--staged", action="store_true", help="scan files staged in the git index (for pre-commit)")
    parser.add_argument("--path", action="append", default=[], metavar="PATH",
                        help="scan a specific file or directory instead of tracked repository files")
    parser.add_argument("--rules", default=None, metavar="PATH",
                        help="path to a private local rules JSON file (default: .safety-rules.local.json)")
    parser.add_argument("--require-local-rules", action="store_true",
                        help="fail if no local private rules file is loaded")
    parser.add_argument("--skip-git-identity", action="store_true",
                        help="skip git log and git config identity checks (non-git temp directories only)")
    args = parser.parse_args(argv)

    rules = compile_builtin_rules()
    local_rules = []
    identity_cfg = {}
    blocked_patterns = []
    loaded_rules_path = None

    rules_path = Path(args.rules).expanduser().resolve() if args.rules else DEFAULT_LOCAL_RULES
    if rules_path.exists():
        local_rules, identity_cfg, blocked_patterns = load_local_rules(rules_path)
        rules.extend(local_rules)
        loaded_rules_path = rules_path
    elif args.rules:
        print(f"ERROR: rules file not found: {rules_path}", file=sys.stderr)
        return 2
    elif args.require_local_rules:
        print(f"ERROR: local private rules file is required but missing: {rules_path}", file=sys.stderr)
        return 2

    if args.require_local_rules and loaded_rules_path is None:
        print(f"ERROR: local private rules file is required but missing: {rules_path}", file=sys.stderr)
        return 2

    total_rules = len(rules) + len(blocked_patterns)
    counter = Counter()
    file_findings = []
    scanned_files = 0
    binary_files = 0
    git_roots = []
    syntax_entries = []

    if args.path:
        for label, abs_path in walk_paths(args.path):
            data = read_file_bytes(abs_path)
            findings, is_bin = scan_bytes(label, data, rules, counter)
            file_findings.extend(findings)
            scanned_files += 1
            syntax_entries.append((label, data))
            if is_bin:
                binary_files += 1
            root = find_git_root(abs_path if abs_path.is_dir() else abs_path.parent)
            if root and root not in git_roots:
                git_roots.append(root)
    else:
        if args.staged:
            repo_root = find_git_root(REPO_ROOT)
            if repo_root is None:
                print("ERROR: --staged requires running inside a git repository", file=sys.stderr)
                return 2
            entries = collect_repo_files(repo_root, staged=True)
            git_roots = [repo_root]
        else:
            repo_root = find_git_root(REPO_ROOT) or REPO_ROOT
            entries = collect_repo_files(repo_root, staged=False)
            git_roots = [repo_root]
        syntax_entries = entries
        for rel, data in entries:
            findings, is_bin = scan_bytes(rel, data, rules, counter)
            file_findings.extend(findings)
            scanned_files += 1
            if is_bin:
                binary_files += 1

    file_findings.extend(check_syntax(syntax_entries))
    node_missing = shutil.which("node") is None
    mjs_total = sum(rel.endswith(".mjs") for rel, _ in syntax_entries)
    print(f"syntax_checked: py={sum(r.endswith('.py') for r, _ in syntax_entries)} "
          f"json={sum(r.endswith('.json') for r, _ in syntax_entries)} mjs={mjs_total} "
          f"mjs_unverified={mjs_total if node_missing else 0} "
          f"({'node not found' if node_missing else 'node=ok'})")

    identity_findings = []
    commits_checked = 0
    if args.skip_git_identity:
        git_roots = []
    for root in git_roots:
        findings, commits = check_git_identity(root, rules, blocked_patterns, identity_cfg, counter)
        identity_findings.extend(findings)
        commits_checked += commits
    if args.skip_git_identity and not args.path:
        git_roots = []

    all_findings = file_findings + identity_findings
    if all_findings:
        for path_label, lineno_or_scope, rule_name, snippet in all_findings:
            if path_label == "git-identity":
                print(f"git-identity: {lineno_or_scope} [{rule_name}] {snippet}")
            else:
                print(f"{path_label}:{lineno_or_scope}: [{rule_name}] {snippet}")
        print(
            f"FAILED: {len(all_findings)} finding(s); scanned_files={scanned_files} "
            f"commits_checked={commits_checked} rules={total_rules} "
            f"(builtin={len(rules) - len(local_rules)}, local={len(local_rules) + len(blocked_patterns)})",
            file=sys.stderr,
        )
        return 1

    local_count = len(local_rules) + len(blocked_patterns)
    builtin_count = total_rules - local_count
    rules_note = str(loaded_rules_path) if loaded_rules_path else "none"
    print("OK: public-safety audit passed")
    print(f"scanned_files={scanned_files} binary_skipped={binary_files}")
    print(f"commits_checked={commits_checked}")
    print(f"rules={total_rules} (builtin={builtin_count}, local={local_count}; local_rules_file={rules_note})")
    if args.skip_git_identity or not git_roots:
        print("git_identity=skipped")
    else:
        print("git_identity=checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
