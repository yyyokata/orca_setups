#!/usr/bin/env python3
"""Sanitized local-to-repository sync helper.

Reads a local-only JSON config (default: `sync.config.local.json` in this
repository, gitignored), copies single files or directory trees from local
source paths into repository target paths, applies configured literal/regex
redaction rules to text files, and validates the result with
`scripts/audit-public-safety.py`.

Each mapping has a `mode`:
  * `sync` (default): redact and write the target file(s) into the repository;
  * `diff-only`: compare/redact for diff preview and reporting only; never
    write to the repository, so hand-abstracted or template-parameterized files
    are not regressed by a raw local mirror.

Safety properties:
  * never runs `git commit`, `git push`, or any network operation;
  * `--dry-run` never writes to the repository working tree; it validates the
    planned result on a temporary copy instead;
  * real sync runs the public-safety audit after writing and exits non-zero if
    any finding remains.

Exit codes:
  0  sync (or dry-run) succeeded and audit passed
  1  audit failed / sync blocked
  2  usage or configuration error
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AUDIT_SCRIPT = REPO_ROOT / "scripts" / "audit-public-safety.py"
DEFAULT_CONFIG = REPO_ROOT / "sync.config.local.json"
DEFAULT_EXCLUDES = [
    ".git",
    ".git/**",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
]
TEMP_COPY_IGNORES = {
    ".git", "__pycache__", "node_modules", ".pytest_cache",
    ".safety-rules.local.json", "sync.config.local.json",
    "quota-hud.config.json", "quota-hud-state.json", "quota-hud.log",
    "state.json", "state.json.lock", "tokens.json",
}
DIFF_PREVIEW_LINES = 60


class SyncError(Exception):
    """User-facing configuration or usage error (exit code 2)."""


@dataclass
class ReplacementRule:
    name: str
    mode: str
    source: str
    target: str
    flags: int = 0
    case_sensitive: bool = True
    regex: re.Pattern | None = None

    def apply(self, text: str) -> tuple[str, int]:
        if self.mode == "literal":
            if self.case_sensitive:
                count = text.count(self.source)
                return (text.replace(self.source, self.target), count) if count else (text, 0)
            pattern = re.compile(re.escape(self.source), self.flags | re.IGNORECASE)
            return pattern.subn(self.target, text)
        return self.regex.subn(self.target, text)


@dataclass
class Mapping:
    name: str
    source: Path
    target: str
    kind: str
    include: list[str]
    exclude: list[str]
    use_global_replacements: bool
    extra_replacements: list[ReplacementRule]
    mode: str = "sync"


@dataclass
class PlannedFile:
    target_rel: str
    source_abs: Path
    data: bytes
    binary: bool
    text_changed: bool
    stats: Counter = field(default_factory=Counter)
    status: str = "unchanged"
    added: int = 0
    removed: int = 0
    diff_lines: list[str] = field(default_factory=list)
    diff_only: bool = False


def parse_flags(value: str) -> int:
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
            raise SyncError(f"unsupported regex flag {ch!r}")
    return flags


def parse_replacement_rules(raw_list, default_prefix: str):
    rules = []
    for index, raw in enumerate(raw_list or []):
        if not isinstance(raw, dict):
            raise SyncError(f"replacement rule #{index + 1} must be an object")
        name = str(raw.get("name") or f"{default_prefix}-{index + 1}")
        mode = str(raw.get("mode") or "literal").lower()
        if mode == "literal":
            source = raw.get("from", raw.get("find"))
            target = raw.get("to", raw.get("replace"))
            if not isinstance(source, str) or not source:
                raise SyncError(f"literal replacement {name!r} requires non-empty 'from'")
            if not isinstance(target, str):
                raise SyncError(f"literal replacement {name!r} requires string 'to'")
            case_sensitive = bool(raw.get("caseSensitive", True))
            flags = parse_flags(raw.get("flags", ""))
            rule = ReplacementRule(
                name=name, mode="literal", source=source, target=target,
                flags=flags, case_sensitive=case_sensitive,
            )
        elif mode == "regex":
            pattern = raw.get("pattern", raw.get("from"))
            target = raw.get("replacement", raw.get("to"))
            if not isinstance(pattern, str) or not pattern:
                raise SyncError(f"regex replacement {name!r} requires non-empty 'pattern'")
            if not isinstance(target, str):
                raise SyncError(f"regex replacement {name!r} requires string 'replacement'")
            flags = parse_flags(raw.get("flags", ""))
            try:
                compiled = re.compile(pattern, flags)
            except re.error as exc:
                raise SyncError(f"invalid regex in replacement {name!r}: {exc}") from exc
            rule = ReplacementRule(
                name=name, mode="regex", source=pattern, target=target,
                flags=flags, regex=compiled,
            )
        else:
            raise SyncError(f"replacement {name!r} has unsupported mode {mode!r}")
        rules.append(rule)
    return rules


def glob_to_regex(pattern: str) -> re.Pattern:
    i = 0
    out = []
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def match_pattern(pattern: str, rel_path: str) -> bool:
    pattern = pattern.replace("\\", "/").lstrip("./")
    rel_path = rel_path.replace("\\", "/")
    regex = glob_to_regex(pattern)
    if "/" in pattern:
        return bool(regex.match(rel_path))
    if any(ch in pattern for ch in "*?["):
        return any(regex.match(part) for part in rel_path.split("/"))
    return pattern in rel_path.split("/")


def path_is_excluded(rel_path: str, patterns) -> bool:
    return any(match_pattern(pattern, rel_path) for pattern in patterns)


def path_is_included(rel_path: str, includes) -> bool:
    if not includes:
        return True
    return any(match_pattern(pattern, rel_path) for pattern in includes)


def load_config(config_path: Path):
    if not config_path.exists():
        raise SyncError(
            f"sync config not found: {config_path}\n"
            f"Hint: copy {REPO_ROOT / 'sync.config.example.json'} to sync.config.local.json and edit it."
        )
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"cannot read sync config {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SyncError("sync config must be a JSON object")

    global_rules = parse_replacement_rules(raw.get("replacements"), "replace")
    mappings = []
    raw_mappings = raw.get("mappings")
    if not isinstance(raw_mappings, list) or not raw_mappings:
        raise SyncError("sync config must contain a non-empty 'mappings' array")

    for index, entry in enumerate(raw_mappings):
        if not isinstance(entry, dict):
            raise SyncError(f"mapping #{index + 1} must be an object")
        if entry.get("enabled", True) is False:
            continue
        name = str(entry.get("name") or f"mapping-{index + 1}")
        source_raw = entry.get("source")
        target_raw = entry.get("target")
        if not isinstance(source_raw, str) or not source_raw:
            raise SyncError(f"mapping {name!r} requires string 'source'")
        if not isinstance(target_raw, str) or not target_raw or Path(target_raw).is_absolute():
            raise SyncError(f"mapping {name!r} requires relative string 'target'")
        target = posixpath.normpath(target_raw.replace("\\", "/"))
        if target.startswith("../") or target == "..":
            raise SyncError(f"mapping {name!r} target escapes repository root: {target_raw!r}")
        source = Path(os.path.expandvars(os.path.expanduser(source_raw)))
        kind = str(entry.get("kind") or "auto").lower()
        if kind not in ("auto", "file", "dir"):
            raise SyncError(f"mapping {name!r} has unsupported kind {kind!r}")
        mode = str(entry.get("mode") or "sync").lower()
        if mode == "compare-only":
            mode = "diff-only"
        if mode not in ("sync", "diff-only"):
            raise SyncError(f"mapping {name!r} has unsupported mode {mode!r} (use 'sync' or 'diff-only')")
        include = entry.get("include") or []
        exclude = entry.get("exclude") or []
        if not isinstance(include, list) or not isinstance(exclude, list):
            raise SyncError(f"mapping {name!r} include/exclude must be arrays")
        extra = parse_replacement_rules(
            entry.get("extraReplacements") or entry.get("replacementsOverride"),
            f"{name}-rule",
        )
        mappings.append(Mapping(
            name=name, source=source, target=target, kind=kind,
            include=[str(v) for v in include],
            exclude=[str(v) for v in exclude],
            use_global_replacements=bool(entry.get("replacements", True)),
            extra_replacements=extra,
            mode=mode,
        ))
    if not mappings:
        raise SyncError("all mappings are disabled; nothing to sync")
    return raw, global_rules, mappings


def expand_mapping(mapping: Mapping):
    """Return list of (target_rel, source_abs)."""
    source = mapping.source
    if not source.exists():
        raise SyncError(f"mapping {mapping.name!r} source does not exist: {source}")
    kind = mapping.kind
    if kind == "auto":
        kind = "file" if source.is_file() else "dir"
    if kind != ("file" if source.is_file() else "dir"):
        raise SyncError(f"mapping {mapping.name!r} kind={kind!r} does not match source {source}")

    entries = []
    if kind == "file":
        target_rel = mapping.target
        if mapping.target.endswith("/") or (REPO_ROOT / target_rel).is_dir():
            target_rel = posixpath.join(target_rel, source.name)
        entries.append((target_rel, source))
        return entries

    target_base = mapping.target.rstrip("/")
    excludes = list(DEFAULT_EXCLUDES) + mapping.exclude
    for dirpath, dirnames, filenames in os.walk(source):
        current = Path(dirpath)
        rel_dir = current.relative_to(source).as_posix()
        kept_dirs = []
        for dirname in sorted(dirnames):
            rel = dirname if rel_dir == "." else f"{rel_dir}/{dirname}"
            if path_is_excluded(rel, excludes):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if path_is_excluded(rel, excludes) or not path_is_included(rel, mapping.include):
                continue
            file_path = current / filename
            if file_path.is_symlink() or not file_path.is_file():
                continue
            target_rel = posixpath.join(target_base, rel) if target_base not in ("", ".") else rel
            entries.append((target_rel, file_path))
    return entries


def build_plan(config):
    raw, global_rules, mappings = config
    plan: dict[str, PlannedFile] = {}
    mapping_order = []
    for mapping in mappings:
        mapping_order.append(mapping)
        entries = expand_mapping(mapping)
        # Skip .gitignore of a mapping source only if explicitly excluded by config.
        for target_rel, source_abs in entries:
            if target_rel in plan:
                # Later mappings win, but keep deterministic ordering.
                del plan[target_rel]
            data = source_abs.read_bytes()
            binary = b"\x00" in data[:8192]
            stats = Counter()
            text_changed = False
            if not binary:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    binary = True
                else:
                    new_text = text
                    rules = []
                    if mapping.use_global_replacements:
                        rules.extend(global_rules)
                    rules.extend(mapping.extra_replacements)
                    for rule in rules:
                        new_text, count = rule.apply(new_text)
                        if count:
                            stats[rule.name] += count
                    if new_text != text:
                        data = new_text.encode("utf-8")
                        text_changed = True
            planned = PlannedFile(
                target_rel=target_rel, source_abs=source_abs, data=data,
                binary=binary, text_changed=text_changed, stats=stats,
                diff_only=(mapping.mode == "diff-only"),
            )
            target_abs = REPO_ROOT / target_rel
            if not target_abs.exists():
                planned.status = "new"
            elif target_abs.is_file() and target_abs.read_bytes() == data:
                planned.status = "unchanged"
            else:
                planned.status = "modified"
                if not binary and target_abs.is_file():
                    try:
                        old_text = target_abs.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        old_text = None
                    if old_text is not None:
                        new_text = data.decode("utf-8", "replace")
                        diff = list(difflib.unified_diff(
                            old_text.splitlines(keepends=True),
                            new_text.splitlines(keepends=True),
                            fromfile=f"a/{target_rel}", tofile=f"b/{target_rel}",
                        ))
                        planned.diff_lines = [ln.rstrip("\n") for ln in diff]
                        added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
                        removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
                        planned.added, planned.removed = added, removed
            plan[target_rel] = planned
    return plan


def format_plan(plan: dict[str, PlannedFile], *, show_diff: bool):
    statuses = Counter(pf.status for pf in plan.values())
    diff_only_count = sum(1 for pf in plan.values() if pf.diff_only)
    diff_only_note = f", diff-only={diff_only_count}" if diff_only_count else ""
    print(f"Planned files: {len(plan)} (new={statuses['new']}, modified={statuses['modified']}, unchanged={statuses['unchanged']}{diff_only_note})")
    for rel in sorted(plan):
        pf = plan[rel]
        rule_note = ""
        if pf.stats:
            rule_note = " rules=" + ",".join(f"{k}:{v}" for k, v in sorted(pf.stats.items()))
        size_note = f" (+{pf.added}/-{pf.removed})" if pf.status == "modified" and not pf.binary else ""
        kind_note = " [binary]" if pf.binary else ""
        scope_note = " [diff-only: not written]" if pf.diff_only else ""
        label = "DIFF-ONLY" if pf.diff_only else pf.status.upper()
        print(f"  {label:9s} {rel}{size_note}{kind_note}{scope_note}{rule_note}")
        print(f"            <- {pf.source_abs}")
    if show_diff:
        for rel in sorted(plan):
            pf = plan[rel]
            if pf.status == "modified" and pf.diff_lines:
                print(f"\n--- diff summary: {rel} ({len(pf.diff_lines)} diff lines) ---")
                for line in pf.diff_lines[:DIFF_PREVIEW_LINES]:
                    print(line)
                if len(pf.diff_lines) > DIFF_PREVIEW_LINES:
                    print(f"... ({len(pf.diff_lines) - DIFF_PREVIEW_LINES} more diff lines omitted)")


def format_replacement_stats(plan: dict[str, PlannedFile], global_rules):
    totals = Counter()
    for pf in plan.values():
        totals.update(pf.stats)
    total_applied = sum(totals.values())
    print(f"\nReplacement stats: total_applied={total_applied}")
    if not totals:
        print("  (no replacement rule matched any synced file)")
    for name, count in sorted(totals.items()):
        print(f"  {name}: {count}")
    declared = [rule.name for rule in global_rules]
    for rule_name in declared:
        if rule_name not in totals:
            print(f"  {rule_name}: 0 (declared, no match)")
    return total_applied


def copy_repo_to_temp(temp_root: Path) -> Path:
    temp_repo = temp_root / "repo"

    def ignore(directory, names):
        ignored = set()
        for name in names:
            if name in TEMP_COPY_IGNORES or name.endswith((".pyc", ".pyo")):
                ignored.add(name)
        return ignored

    shutil.copytree(REPO_ROOT, temp_repo, ignore=ignore, symlinks=False)
    return temp_repo


def resolve_audit_rules(raw_config):
    audit_cfg = raw_config.get("audit") or {}
    rules_value = audit_cfg.get("rules", ".safety-rules.local.json")
    if not rules_value:
        return None
    rules_path = Path(rules_value)
    if not rules_path.is_absolute():
        rules_path = REPO_ROOT / rules_path
    return rules_path if rules_path.exists() else None


def run_audit_on_temp(plan: dict[str, PlannedFile], raw_config):
    temp_root = Path(tempfile.mkdtemp(prefix="orca_setups_sync_audit_"))
    try:
        temp_repo = copy_repo_to_temp(temp_root)
        for rel, pf in plan.items():
            if pf.diff_only:
                continue
            dest = temp_repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(pf.data)
        cmd = [sys.executable, str(AUDIT_SCRIPT), "--path", str(temp_repo), "--skip-git-identity"]
        rules_path = resolve_audit_rules(raw_config)
        if rules_path is not None:
            cmd.extend(["--rules", str(rules_path), "--require-local-rules"])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        print("\n--- public-safety audit on temporary copy ---")
        if proc.stdout.strip():
            print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        print(f"audit_exit={proc.returncode}")
        return proc.returncode
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def run_audit_in_repo():
    cmd = [sys.executable, str(AUDIT_SCRIPT)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    print("\n--- public-safety audit on repository ---")
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    print(f"audit_exit={proc.returncode}")
    return proc.returncode


def audit_untracked_targets(plan: dict[str, PlannedFile]):
    tracked_proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
    )
    tracked = set()
    if tracked_proc.returncode == 0:
        tracked = {p for p in tracked_proc.stdout.decode("utf-8", "replace").split("\0") if p}
    rc = 0
    for rel, pf in plan.items():
        if pf.diff_only:
            continue
        if pf.status == "new" and rel not in tracked:
            cmd = [sys.executable, str(AUDIT_SCRIPT), "--path", str(REPO_ROOT / rel)]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            print(f"\n--- public-safety audit on new file: {rel} ---")
            if proc.stdout.strip():
                print(proc.stdout.strip())
            if proc.stderr.strip():
                print(proc.stderr.strip(), file=sys.stderr)
            print(f"audit_exit={proc.returncode}")
            if proc.returncode != 0:
                rc = proc.returncode
    return rc


def show_git_summary():
    print("\n--- git status -s ---")
    status = subprocess.run(["git", "-C", str(REPO_ROOT), "status", "-s"], capture_output=True, text=True)
    print(status.stdout.rstrip() or "(clean)")
    print("\n--- git diff --stat ---")
    diff = subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--stat"], capture_output=True, text=True)
    print(diff.stdout.rstrip() or "(empty)")
    print("\nReminder: review the changes above, then commit and push manually. This script never commits or pushes.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sync and sanitize local sources into this public-ready repository.")
    parser.add_argument("--config", default=None, help="path to sync config (default: sync.config.local.json in repository root)")
    parser.add_argument("--dry-run", action="store_true", help="plan, preview, and audit on a temporary copy without modifying the repository")
    args = parser.parse_args(argv)

    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_CONFIG
    try:
        raw_config, global_rules, mappings = load_config(config_path)
        print(f"Sync config: {config_path}")
        print(f"Mappings: {len(mappings)} (global replacement rules: {len(global_rules)})")
        plan = build_plan((raw_config, global_rules, mappings))
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    format_plan(plan, show_diff=args.dry_run)
    format_replacement_stats(plan, global_rules)

    if args.dry_run:
        audit_rc = run_audit_on_temp(plan, raw_config)
        if audit_rc != 0:
            print("\nBLOCKED: dry-run security audit failed on the temporary copy.", file=sys.stderr)
            return 1
        print("\nDry-run complete: repository working tree was NOT modified.")
        return 0

    written = []
    skipped_diff_only = []
    for rel in sorted(plan):
        pf = plan[rel]
        if pf.diff_only:
            skipped_diff_only.append(rel)
            continue
        if pf.status == "unchanged":
            continue
        dest = REPO_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pf.data)
        written.append(rel)
    print(f"\nWritten files: {len(written)}")
    for rel in written:
        print(f"  {rel}")
    if skipped_diff_only:
        print(f"\nDiff-only files skipped (compare only, not written): {len(skipped_diff_only)}")
        for rel in skipped_diff_only:
            pf = plan[rel]
            note = "diff detected" if pf.status != "unchanged" else "matches tracked file"
            print(f"  {rel} ({note})")

    audit_rc = run_audit_in_repo()
    if audit_rc == 0:
        audit_rc = audit_untracked_targets(plan)
    if audit_rc != 0:
        print("\nBLOCKED: public-safety audit failed after sync. Do NOT commit or push; fix findings and rerun.", file=sys.stderr)
        return 1

    show_git_summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
