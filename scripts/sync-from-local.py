#!/usr/bin/env python3
"""Sanitized local-to-repository sync helper with drift and untracked detection.

Reads a local-only JSON config (default: `sync.config.local.json` in this
repository, gitignored), maps declared local files into repository target
paths, and validates the result with `scripts/audit-public-safety.py`.

Supported sync modes:
  * `mirror`: byte-exact copy from source to target;
  * `transform`: deterministic literal/regex replacement rules (global rules
    plus optional per-file overrides) generate a sanitized copy;
  * `ignore`: explicitly register a private/temporary/local-only file so it is
    not copied and is not reported as untracked;
  * `diff-only` (legacy/hand-maintained): compare the transformed copy with the
    repository target and report drift, but never write the target.

Controlled directories (`watched_dirs`): every regular file under a watched
directory must be registered in `files` (or legacy `mappings`) or matched by an
`ignore` entry / default ignore glob; otherwise it is reported as `untracked`.
This prevents new scripts and rules from silently escaping sync.

Modes:
  --check-drift   read-only drift report over all mappings and watched dirs
  --json          machine-readable output (especially with --check-drift)
  --strict-untracked  with --check-drift: return exit 2 if untracked exists
  --dry-run       plan, preview, and audit on a temporary copy without writes

Safety properties:
  * never runs `git commit`, `git push`, or any network operation;
  * `--dry-run` never writes to the repository working tree; it validates the
    planned result on a temporary copy instead;
  * real sync audits the planned result on a temporary copy before writing and
    audits the repository after writing; failures roll back written files.

Exit codes:
  0  sync/check succeeded (clean for --check-drift)
  1  audit failed / sync blocked / drift detected by --check-drift
  2  usage or configuration error, or untracked files with --strict-untracked
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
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
DEFAULT_IGNORE_PATTERNS = [
    ".git/**",
    "**/.git/**",
    "__pycache__/**",
    "**/__pycache__/**",
    "*.pyc",
    "*.pyo",
    "*.log",
    "*.local.*",
    "**/*.local.*",
    ".DS_Store",
    "**/.DS_Store",
    "Thumbs.db",
    ".pytest_cache/**",
    "**/.pytest_cache/**",
    "node_modules/**",
    "**/node_modules/**",
    "*.tmp",
    "*.swp",
    "*~",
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
class FileSpec:
    name: str
    source: Path
    target: str | None
    kind: str
    include: list[str]
    exclude: list[str]
    mode: str
    use_global_replacements: bool
    extra_replacements: list[ReplacementRule]
    reason: str = ""
    accepted_sha256: str = ""


@dataclass
class WatchedDir:
    name: str
    path: Path
    ignore: list[str]


@dataclass
class SyncConfig:
    config_path: Path
    raw: dict
    global_rules: list[ReplacementRule]
    files: list[FileSpec]
    watched_dirs: list[WatchedDir]
    default_ignore: list[str]
    ignore_patterns: list[str]
    ignore_paths: list[Path]


@dataclass
class ResolvedFile:
    name: str
    source_abs: Path
    target_rel: str
    mode: str
    use_global_replacements: bool
    extra_replacements: list[ReplacementRule]
    reason: str = ""
    accepted_sha256: str = ""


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
    mode: str = "mirror"
    accepted_sha256: str = ""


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
    if raw_list is None:
        return rules
    if not isinstance(raw_list, list):
        raise SyncError(f"replacement rules for {default_prefix!r} must be an array")
    for index, raw in enumerate(raw_list):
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


def _resolve_source(raw: str, config_path: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not path.is_absolute():
        path = config_path.parent / path
    return Path(os.path.abspath(str(path)))


def _parse_bool_replacements(value, name: str):
    if isinstance(value, bool):
        return value, []
    if isinstance(value, list):
        return False, parse_replacement_rules(value, f"{name}-rule")
    if value is None:
        return True, []
    raise SyncError(f"file {name!r} 'replacements' must be a boolean or rule array")


def _parse_file_entry(entry: dict, index: int, config_path: Path, *, default_mode: str):
    if entry.get("enabled", True) is False:
        return None
    name = str(entry.get("name") or f"file-{index + 1}")
    source_raw = entry.get("source", entry.get("path"))
    if not isinstance(source_raw, str) or not source_raw:
        raise SyncError(f"file {name!r} requires string 'source'")
    source = _resolve_source(source_raw, config_path)

    mode_raw = str(entry.get("mode") or default_mode).lower()
    if mode_raw in ("sync", "transform"):
        mode = "transform"
    elif mode_raw == "mirror":
        mode = "mirror"
    elif mode_raw in ("ignore", "ignored"):
        mode = "ignore"
    elif mode_raw in ("diff-only", "compare-only", "diff_only"):
        mode = "diff-only"
    else:
        raise SyncError(
            f"file {name!r} has unsupported mode {mode_raw!r} "
            "(use 'mirror', 'transform', 'ignore', or 'diff-only')"
        )

    target = None
    target_raw = entry.get("target")
    if mode != "ignore":
        if not isinstance(target_raw, str) or not target_raw:
            raise SyncError(f"file {name!r} requires string 'target'")
        if Path(target_raw).is_absolute():
            raise SyncError(f"file {name!r} requires relative string 'target'")
        target = posixpath.normpath(target_raw.replace("\\", "/"))
        if target.startswith("../") or target == "..":
            raise SyncError(f"file {name!r} target escapes repository root: {target_raw!r}")

    kind = str(entry.get("kind") or "auto").lower()
    if kind not in ("auto", "file", "dir"):
        raise SyncError(f"file {name!r} has unsupported kind {kind!r}")
    include = entry.get("include") or []
    exclude = entry.get("exclude") or []
    if not isinstance(include, list) or not isinstance(exclude, list):
        raise SyncError(f"file {name!r} include/exclude must be arrays")

    rep_value = entry.get("replacements", True)
    use_global, override_rules = _parse_bool_replacements(rep_value, name)
    if "replacementsOverride" in entry and entry.get("replacementsOverride") is not None:
        use_global = False
        override_rules = parse_replacement_rules(
            entry.get("replacementsOverride"), f"{name}-rule"
        )
    extra = parse_replacement_rules(entry.get("extraReplacements"), f"{name}-rule")
    extra = override_rules + extra
    reason = str(entry.get("reason") or entry.get("note") or "")
    accepted_sha256 = str(
        entry.get("acceptedSourceSha256") or entry.get("accepted_sha256") or ""
    ).lower()
    return FileSpec(
        name=name, source=source, target=target, kind=kind,
        include=[str(v) for v in include],
        exclude=[str(v) for v in exclude],
        mode=mode,
        use_global_replacements=use_global,
        extra_replacements=extra,
        reason=reason,
        accepted_sha256=accepted_sha256,
    )


def _parse_watched_dirs(raw_value, config_path: Path) -> list[WatchedDir]:
    watched = []
    if raw_value is None:
        return watched
    entries = []
    if isinstance(raw_value, dict):
        for raw_path, value in raw_value.items():
            if isinstance(value, list):
                entries.append({"path": raw_path, "ignore": value})
            elif isinstance(value, dict):
                item = {"path": raw_path}
                item.update(value)
                entries.append(item)
            else:
                entries.append({"path": raw_path})
    elif isinstance(raw_value, list):
        entries = raw_value
    else:
        raise SyncError("'watched_dirs' must be an array or object")

    for index, entry in enumerate(entries):
        if isinstance(entry, str):
            raw_path = entry
            ignore = []
            name = f"watched-{index + 1}"
        elif isinstance(entry, dict):
            if entry.get("enabled", True) is False:
                continue
            raw_path = entry.get("path", entry.get("dir", entry.get("source")))
            ignore = entry.get("ignore") or []
            name = str(entry.get("name") or f"watched-{index + 1}")
        else:
            raise SyncError(f"watched_dirs entry #{index + 1} must be a string or object")
        if not isinstance(raw_path, str) or not raw_path:
            raise SyncError(f"watched_dirs entry #{index + 1} requires string 'path'")
        if not isinstance(ignore, list):
            raise SyncError(f"watched_dirs entry {name!r} ignore must be an array")
        watched.append(WatchedDir(
            name=name,
            path=_resolve_source(raw_path, config_path),
            ignore=[str(v) for v in ignore],
        ))
    return watched


def _parse_ignore_specs(raw_value, config_path: Path):
    patterns: list[str] = []
    paths: list[Path] = []
    if raw_value is None:
        return patterns, paths
    entries = []
    if isinstance(raw_value, dict):
        for spec, value in raw_value.items():
            if isinstance(value, dict):
                item = {"path": spec}
                item.update(value)
                entries.append(item)
            else:
                entries.append({"path": spec})
    elif isinstance(raw_value, list):
        entries = raw_value
    else:
        raise SyncError("'ignore' must be an array or object")

    for index, entry in enumerate(entries):
        if isinstance(entry, str):
            spec = entry
        elif isinstance(entry, dict):
            spec = entry.get("path", entry.get("glob", entry.get("pattern")))
        else:
            raise SyncError(f"ignore entry #{index + 1} must be a string or object")
        if not isinstance(spec, str) or not spec:
            raise SyncError(f"ignore entry #{index + 1} requires non-empty path/glob")
        has_glob = any(ch in spec for ch in "*?[")
        is_abs = spec.startswith(("~", "/"))
        if is_abs and not has_glob:
            paths.append(_resolve_source(spec, config_path))
        elif is_abs:
            patterns.append(spec)
        else:
            patterns.append(spec)
    return patterns, paths


def load_config(config_path: Path) -> SyncConfig:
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
    watched_dirs = _parse_watched_dirs(raw.get("watched_dirs"), config_path)

    default_ignore = raw.get("default_ignore") or raw.get("defaultIgnore") or []
    if not isinstance(default_ignore, list):
        raise SyncError("'default_ignore' must be an array")
    default_ignore = [str(v) for v in default_ignore]

    ignore_patterns, ignore_paths = _parse_ignore_specs(raw.get("ignore"), config_path)

    files: list[FileSpec] = []
    if "files" in raw:
        raw_files = raw.get("files")
        entries = []
        if isinstance(raw_files, dict):
            for src, value in raw_files.items():
                if isinstance(value, str):
                    entries.append({"source": src, "target": value})
                elif isinstance(value, dict):
                    item = {"source": src}
                    item.update(value)
                    entries.append(item)
                else:
                    raise SyncError(f"files entry for {src!r} must be a string or object")
        elif isinstance(raw_files, list):
            entries = raw_files
        elif raw_files is not None:
            raise SyncError("'files' must be an array or object")
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise SyncError(f"files entry #{index + 1} must be an object")
            spec = _parse_file_entry(entry, index, config_path, default_mode="mirror")
            if spec is not None:
                files.append(spec)

    if "mappings" in raw:
        raw_mappings = raw.get("mappings")
        if raw_mappings is not None and not isinstance(raw_mappings, list):
            raise SyncError("'mappings' must be an array")
        for index, entry in enumerate(raw_mappings or []):
            if not isinstance(entry, dict):
                raise SyncError(f"mapping #{index + 1} must be an object")
            spec = _parse_file_entry(entry, index, config_path, default_mode="transform")
            if spec is not None:
                files.append(spec)

    if "files" not in raw and "mappings" not in raw:
        raise SyncError("sync config must contain a 'files' or 'mappings' array")
    if not files and not watched_dirs:
        raise SyncError("all mappings are disabled; nothing to sync")

    return SyncConfig(
        config_path=config_path,
        raw=raw,
        global_rules=global_rules,
        files=files,
        watched_dirs=watched_dirs,
        default_ignore=default_ignore,
        ignore_patterns=ignore_patterns,
        ignore_paths=ignore_paths,
    )


def expand_specs(config: SyncConfig):
    """Expand declared file specs into concrete resolved files."""
    resolved: list[ResolvedFile] = []
    missing: list[str] = []
    registered_sources: set[Path] = set()
    ignored_paths: list[Path] = list(config.ignore_paths)

    for spec in config.files:
        if spec.mode == "ignore":
            resolved_path = spec.source.resolve()
            registered_sources.add(resolved_path)
            ignored_paths.append(resolved_path)
            continue

        source = spec.source
        if not source.exists():
            missing.append(str(source))
            registered_sources.add(source.resolve())
            continue

        kind = spec.kind
        if kind == "auto":
            kind = "file" if source.is_file() else "dir"
        if kind != ("file" if source.is_file() else "dir"):
            raise SyncError(
                f"file {spec.name!r} kind={kind!r} does not match source {source}"
            )

        if kind == "file":
            target_rel = spec.target
            if target_rel.endswith("/") or (REPO_ROOT / target_rel).is_dir():
                target_rel = posixpath.join(target_rel, source.name)
            registered_sources.add(source.resolve())
            resolved.append(ResolvedFile(
                name=spec.name,
                source_abs=source,
                target_rel=target_rel,
                mode=spec.mode,
                use_global_replacements=spec.use_global_replacements,
                extra_replacements=spec.extra_replacements,
                reason=spec.reason,
                accepted_sha256=spec.accepted_sha256,
            ))
            continue

        target_base = (spec.target or "").rstrip("/")
        excludes = list(DEFAULT_EXCLUDES) + spec.exclude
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
                if path_is_excluded(rel, excludes) or not path_is_included(rel, spec.include):
                    continue
                file_path = current / filename
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                target_rel = (
                    posixpath.join(target_base, rel)
                    if target_base not in ("", ".")
                    else rel
                )
                registered_sources.add(file_path.resolve())
                resolved.append(ResolvedFile(
                    name=spec.name,
                    source_abs=file_path,
                    target_rel=target_rel,
                    mode=spec.mode,
                    use_global_replacements=spec.use_global_replacements,
                    extra_replacements=spec.extra_replacements,
                    reason=spec.reason,
                    accepted_sha256=spec.accepted_sha256,
                ))

    return resolved, missing, registered_sources, ignored_paths


def evaluate_plan(config: SyncConfig):
    resolved, missing, registered_sources, ignored_paths = expand_specs(config)
    plan: dict[str, PlannedFile] = {}
    for rf in resolved:
        try:
            data = rf.source_abs.read_bytes()
        except OSError:
            missing.append(str(rf.source_abs))
            continue
        binary = b"\x00" in data[:8192]
        stats = Counter()
        text_changed = False
        apply_rules = (
            rf.mode == "transform"
            or (rf.mode == "diff-only" and (rf.use_global_replacements or rf.extra_replacements))
        )
        if apply_rules and not binary:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                binary = True
            else:
                rules = []
                if rf.use_global_replacements:
                    rules.extend(config.global_rules)
                rules.extend(rf.extra_replacements)
                new_text = text
                for rule in rules:
                    new_text, count = rule.apply(new_text)
                    if count:
                        stats[rule.name] += count
                if new_text != text:
                    data = new_text.encode("utf-8")
                    text_changed = True

        target_abs = REPO_ROOT / rf.target_rel
        status = "unchanged"
        added = removed = 0
        diff_lines: list[str] = []
        if not target_abs.exists():
            status = "new"
        elif target_abs.is_file() and target_abs.read_bytes() == data:
            status = "unchanged"
        else:
            status = "modified"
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
                        fromfile=f"a/{rf.target_rel}", tofile=f"b/{rf.target_rel}",
                    ))
                    diff_lines = [ln.rstrip("\n") for ln in diff]
                    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
                    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))

        plan[rf.target_rel] = PlannedFile(
            target_rel=rf.target_rel,
            source_abs=rf.source_abs,
            data=data,
            binary=binary,
            text_changed=text_changed,
            stats=stats,
            status=status,
            added=added,
            removed=removed,
            diff_lines=diff_lines,
            diff_only=(rf.mode == "diff-only"),
            mode=rf.mode,
            accepted_sha256=rf.accepted_sha256,
        )

    for wd in config.watched_dirs:
        if not wd.path.exists():
            missing.append(str(wd.path))

    return plan, missing, registered_sources, ignored_paths


def _is_ignored_abs(path: Path, ignored_paths: list[Path]) -> bool:
    resolved = path.resolve()
    for ignored in ignored_paths:
        try:
            ignored_resolved = ignored.resolve()
        except OSError:
            ignored_resolved = ignored
        if resolved == ignored_resolved or ignored_resolved in resolved.parents:
            return True
    return False


def scan_untracked(config: SyncConfig, registered_sources: set[Path],
                   ignored_paths: list[Path]) -> list[str]:
    untracked: list[str] = []
    base_patterns = (
        list(DEFAULT_IGNORE_PATTERNS)
        + list(config.default_ignore)
        + list(config.ignore_patterns)
    )
    for wd in config.watched_dirs:
        if not wd.path.is_dir():
            continue
        patterns = base_patterns + wd.ignore
        for dirpath, dirnames, filenames in os.walk(wd.path):
            current = Path(dirpath)
            rel_dir = current.relative_to(wd.path).as_posix()
            kept_dirs = []
            for dirname in sorted(dirnames):
                rel = dirname if rel_dir == "." else f"{rel_dir}/{dirname}"
                if path_is_excluded(rel, patterns) or path_is_excluded(rel + "/_", patterns):
                    continue
                kept_dirs.append(dirname)
            dirnames[:] = kept_dirs
            for filename in sorted(filenames):
                rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
                if path_is_excluded(rel, patterns):
                    continue
                file_path = current / filename
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                if _is_ignored_abs(file_path, ignored_paths):
                    continue
                if file_path.resolve() in registered_sources:
                    continue
                untracked.append(str(file_path))
    return sorted(set(untracked))


def build_drift_report(config: SyncConfig):
    plan, missing, registered_sources, ignored_paths = evaluate_plan(config)
    untracked = scan_untracked(config, registered_sources, ignored_paths)
    changed = {"mirror": [], "transform": []}
    diff_only_changed = []
    for rel in sorted(plan):
        pf = plan[rel]
        if pf.status == "unchanged":
            continue
        if pf.mode == "diff-only":
            if pf.accepted_sha256 and hashlib.sha256(pf.data).hexdigest() == pf.accepted_sha256:
                continue
            diff_only_changed.append(rel)
        elif pf.mode in ("mirror", "transform"):
            changed[pf.mode].append(rel)
    missing_sorted = sorted(set(missing))
    ok = not (
        changed["mirror"]
        or changed["transform"]
        or diff_only_changed
        or untracked
        or missing_sorted
    )
    report = {
        "ok": ok,
        "changed": changed,
        "diff_only_changed": diff_only_changed,
        "untracked": untracked,
        "missing": missing_sorted,
        "ignored": sum(1 for spec in config.files if spec.mode == "ignore") + len(ignored_paths),
        "watched_dirs": [str(wd.path) for wd in config.watched_dirs],
        "summary": {
            "changed": len(changed["mirror"]) + len(changed["transform"]),
            "mirror_changed": len(changed["mirror"]),
            "transform_changed": len(changed["transform"]),
            "diff_only_changed": len(diff_only_changed),
            "untracked": len(untracked),
            "missing": len(missing_sorted),
            "ok": ok,
        },
    }
    return report, plan


def format_drift_report(report: dict):
    summary = report["summary"]
    status = "OK" if report["ok"] else "DRIFT"
    print(f"Drift check: {status}")
    print(
        f"  changed={summary['changed']} "
        f"(mirror={summary['mirror_changed']}, transform={summary['transform_changed']}) "
        f"diff_only_changed={summary['diff_only_changed']} "
        f"untracked={summary['untracked']} missing={summary['missing']}"
    )
    for key in ("mirror", "transform"):
        if report["changed"][key]:
            print(f"  changed[{key}]:")
            for rel in report["changed"][key]:
                print(f"    {rel}")
    for label, key in (
        ("diff-only changed", "diff_only_changed"),
        ("untracked", "untracked"),
        ("missing", "missing"),
    ):
        if report[key]:
            print(f"  {label}:")
            for item in report[key]:
                print(f"    {item}")


def format_plan(plan: dict[str, PlannedFile], *, show_diff: bool):
    statuses = Counter(pf.status for pf in plan.values())
    diff_only_count = sum(1 for pf in plan.values() if pf.diff_only)
    diff_only_note = f", diff-only={diff_only_count}" if diff_only_count else ""
    print(
        f"Planned files: {len(plan)} (new={statuses['new']}, "
        f"modified={statuses['modified']}, unchanged={statuses['unchanged']}{diff_only_note})"
    )
    for rel in sorted(plan):
        pf = plan[rel]
        rule_note = ""
        if pf.stats:
            rule_note = " rules=" + ",".join(f"{k}:{v}" for k, v in sorted(pf.stats.items()))
        size_note = f" (+{pf.added}/-{pf.removed})" if pf.status == "modified" and not pf.binary else ""
        kind_note = " [binary]" if pf.binary else ""
        mode_note = f" [{pf.mode}]"
        scope_note = " [diff-only: not written]" if pf.diff_only else ""
        label = "DIFF-ONLY" if pf.diff_only else pf.status.upper()
        print(f"  {label:9s} {rel}{size_note}{kind_note}{mode_note}{scope_note}{rule_note}")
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


def resolve_audit_rules(raw_config, config_path: Path | None = None):
    audit_cfg = raw_config.get("audit") or {}
    rules_value = audit_cfg.get("rules", ".safety-rules.local.json")
    if not rules_value:
        return None
    rules_path = Path(os.path.expandvars(os.path.expanduser(str(rules_value))))
    candidates = []
    if rules_path.is_absolute():
        candidates.append(rules_path)
    else:
        candidates.append(REPO_ROOT / rules_path)
        if config_path is not None:
            candidates.append(config_path.parent / rules_path)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _audit_cmd_for_path(path: Path, raw_config, config_path: Path | None = None,
                        *, skip_git_identity: bool = False):
    cmd = [sys.executable, str(AUDIT_SCRIPT), "--path", str(path)]
    if skip_git_identity:
        cmd.append("--skip-git-identity")
    rules_path = resolve_audit_rules(raw_config, config_path)
    if rules_path is not None:
        cmd.extend(["--rules", str(rules_path), "--require-local-rules"])
    return cmd


def run_audit_on_temp(plan: dict[str, PlannedFile], raw_config,
                      config_path: Path | None = None):
    temp_root = Path(tempfile.mkdtemp(prefix="orca_setups_sync_audit_"))
    try:
        temp_repo = copy_repo_to_temp(temp_root)
        for rel, pf in plan.items():
            if pf.diff_only:
                continue
            dest = temp_repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(pf.data)
        cmd = _audit_cmd_for_path(
            temp_repo, raw_config, config_path, skip_git_identity=True
        )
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


def run_audit_in_repo(raw_config=None, config_path: Path | None = None):
    if not (REPO_ROOT / ".git").exists():
        cmd = _audit_cmd_for_path(
            REPO_ROOT, raw_config or {}, config_path, skip_git_identity=True
        )
    else:
        cmd = [sys.executable, str(AUDIT_SCRIPT)]
        rules_path = resolve_audit_rules(raw_config, config_path) if raw_config else None
        if rules_path is not None:
            cmd.extend(["--rules", str(rules_path), "--require-local-rules"])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    print("\n--- public-safety audit on repository ---")
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    print(f"audit_exit={proc.returncode}")
    return proc.returncode


def audit_untracked_targets(plan: dict[str, PlannedFile], raw_config=None,
                            config_path: Path | None = None):
    tracked_proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
    )
    tracked = set()
    if tracked_proc.returncode == 0:
        tracked = {
            p for p in tracked_proc.stdout.decode("utf-8", "replace").split("\0") if p
        }
    rc = 0
    for rel, pf in plan.items():
        if pf.diff_only:
            continue
        if pf.status == "new" and rel not in tracked:
            cmd = _audit_cmd_for_path(
                REPO_ROOT / rel, raw_config or {}, config_path
            )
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
    status = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "status", "-s"], capture_output=True, text=True
    )
    print(status.stdout.rstrip() or "(clean)")
    print("\n--- git diff --stat ---")
    diff = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--stat"], capture_output=True, text=True
    )
    print(diff.stdout.rstrip() or "(empty)")
    print(
        "\nReminder: review the changes above, then commit and push manually. "
        "This script never commits or pushes."
    )


def _rollback_snapshots(snapshots):
    for dest, old in reversed(snapshots):
        try:
            if old is None:
                if dest.exists():
                    dest.unlink()
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(old)
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Sync and sanitize local sources into this public-ready repository."
    )
    parser.add_argument(
        "--config", default=None,
        help="path to sync config (default: sync.config.local.json in repository root)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="plan, preview, and audit on a temporary copy without modifying the repository",
    )
    parser.add_argument(
        "--check-drift", action="store_true",
        help="read-only drift and untracked check across mappings and watched dirs",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="emit machine-readable JSON output (with --check-drift)",
    )
    parser.add_argument(
        "--strict-untracked", action="store_true",
        help="with --check-drift: return exit 2 if any untracked file exists",
    )
    args = parser.parse_args(argv)

    config_path = (
        Path(args.config).expanduser().resolve() if args.config else DEFAULT_CONFIG
    )
    try:
        config = load_config(config_path)
        report, plan = build_drift_report(config)
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.check_drift:
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            format_drift_report(report)
        if args.strict_untracked and report["untracked"]:
            return 2
        return 0 if report["ok"] else 1

    if args.strict_untracked:
        print("ERROR: --strict-untracked requires --check-drift", file=sys.stderr)
        return 2

    print(f"Sync config: {config_path}")
    print(
        f"Mappings: {len(config.files)} "
        f"(global replacement rules: {len(config.global_rules)}, "
        f"watched dirs: {len(config.watched_dirs)})"
    )
    format_plan(plan, show_diff=args.dry_run)
    format_replacement_stats(plan, config.global_rules)

    if args.dry_run:
        audit_rc = run_audit_on_temp(plan, config.raw, config_path)
        if audit_rc != 0:
            print(
                "\nBLOCKED: dry-run security audit failed on the temporary copy.",
                file=sys.stderr,
            )
            return 1
        print("\nDry-run complete: repository working tree was NOT modified.")
        return 0

    # Fail-safe: validate the planned result on a temporary copy before writing.
    audit_rc = run_audit_on_temp(plan, config.raw, config_path)
    if audit_rc != 0:
        print(
            "\nBLOCKED: pre-sync security audit failed on the temporary copy. "
            "Repository working tree was NOT modified.",
            file=sys.stderr,
        )
        return 1

    written = []
    skipped_diff_only = []
    snapshots = []
    for rel in sorted(plan):
        pf = plan[rel]
        if pf.diff_only:
            skipped_diff_only.append(rel)
            continue
        if pf.status == "unchanged":
            continue
        dest = REPO_ROOT / rel
        old = dest.read_bytes() if dest.exists() else None
        snapshots.append((dest, old))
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
            if pf.status == "unchanged":
                note = "matches tracked file"
            elif pf.accepted_sha256 and hashlib.sha256(pf.data).hexdigest() == pf.accepted_sha256:
                note = "matches accepted baseline (acknowledged diff)"
            else:
                note = "diff detected"
            print(f"  {rel} ({note})")

    audit_rc = run_audit_in_repo(config.raw, config_path)
    if audit_rc == 0:
        audit_rc = audit_untracked_targets(plan, config.raw, config_path)
    if audit_rc != 0:
        _rollback_snapshots(snapshots)
        print(
            "\nBLOCKED: public-safety audit failed after sync. Written files were "
            "rolled back. Do NOT commit or push; fix findings and rerun.",
            file=sys.stderr,
        )
        return 1

    show_git_summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
