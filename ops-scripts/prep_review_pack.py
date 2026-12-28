#!/usr/bin/env python3
"""Read-only, zero-LLM BASE..HEAD review evidence and pre-entry gate (stdlib)."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def _load_local_profile():
    path = os.environ.get('ORCA_LOCAL_PROFILE') or os.path.expanduser('~/.orca/local-profile.json')
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROFILE = _load_local_profile()
_CFG = _PROFILE.get('prep_review_pack') if isinstance(_PROFILE.get('prep_review_pack'), dict) else {}


def _sanitize_profile_sections(raw):
    if not isinstance(raw, dict):
        return {}
    sections = {}
    for name, heading in raw.items():
        if isinstance(name, str) and name and isinstance(heading, str) and heading:
            sections[name] = heading
    return sections


def _sanitize_profile_matchers(raw):
    if not isinstance(raw, list):
        return []
    matchers = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        profile = item.get('profile')
        if not isinstance(profile, str) or not profile:
            continue
        substrings = []
        raw_substrings = item.get('substrings')
        if isinstance(raw_substrings, list):
            for value in raw_substrings:
                if isinstance(value, str) and value:
                    substrings.append(value.lower())
        tokens = []
        raw_tokens = item.get('tokens')
        if isinstance(raw_tokens, list):
            for value in raw_tokens:
                if isinstance(value, str) and value:
                    tokens.append(value.lower())
        if not substrings and not tokens:
            continue
        matchers.append({
            'profile': profile,
            'substrings': substrings,
            'tokens': tokens,
        })
    return matchers


def _load_profile_config(raw_profile=None):
    profile = _load_local_profile() if raw_profile is None else raw_profile
    cfg = profile.get('prep_review_pack') if isinstance(profile, dict) else None
    if not isinstance(cfg, dict):
        return {}, []
    return (_sanitize_profile_sections(cfg.get('profile_sections')),
            _sanitize_profile_matchers(cfg.get('profile_matchers')))


PROFILE_SECTIONS, PROFILE_MATCHERS = _load_profile_config(_PROFILE)


def _cfg_path(*keys):
    for key in keys:
        value = _CFG.get(key)
        if value:
            return Path(str(value)).expanduser()
    return None


REPOMAP = Path(os.environ.get(
    'ORCA_REPOMAP', str(_CFG.get('repomap') or Path(__file__).resolve().with_name('repomap.py'))))
STATIC_PYTHON = Path(os.environ.get(
    'STATIC_REVIEW_PYTHON', str(_CFG.get('static_python') or '/tmp/static-review-env/bin/python')))
STATIC_ROOT = Path(os.environ.get(
    'STATIC_REVIEW_ROOT', str(_CFG.get('static_root') or Path.home() / '.agents' / 'skills' / 'static-review')))
def _rule_file(name):
    sibling = Path(__file__).resolve().with_name(name)
    return sibling if sibling.is_file() else Path.home() / '.orca' / 'bots' / 'shared-rules' / name


PROTOCOL_FILE = Path(
    os.environ.get('ORCA_REVIEW_PROTOCOL')
    or str(_cfg_path('protocol_file', 'protocol') or _rule_file('code-review-protocol.md'))
).expanduser()
REALITY_PROFILE_FILE = Path(
    os.environ.get('ORCA_REALITY_PROFILE')
    or str(_cfg_path('profile_file', 'reality_profile', 'reality_profile_file', 'profile')
           or _rule_file('production-reality-profile.md'))
).expanduser()
PACK_LIMIT = 32 * 1024
ARCH_RENDER_LIMIT = 4200
GATE_REASON_LIMIT = 1000
STATIC_RENDER_LIMIT = 1800
TOPO_RENDER_LIMIT = 2000
NEIGHBORS_RENDER_LIMIT = 1000

DOC_SUFFIXES = {
    '.md', '.markdown', '.rst', '.adoc', '.org',
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico', '.pdf',
}
DOC_TXT_NAMES = {
    'README.TXT', 'LICENSE.TXT', 'CHANGELOG.TXT', 'NOTICE.TXT',
    'AUTHORS.TXT', 'CONTRIBUTING.TXT', 'HISTORY.TXT',
}
DOC_DIR_RE = re.compile(r'(^|/)docs?/', re.I)
PROD_TXT_RE = re.compile(r'(^|/)(?:cmakelists|requirements[^/]*|constraints[^/]*)\.txt$', re.I)
DOC_STEMS = {'README', 'CHANGELOG', 'LICENSE', 'NOTICE', 'AUTHORS', 'CONTRIBUTING', 'HISTORY'}
TEST_DIR_RE = re.compile(
    r'(^|/)(tests?|__tests__|fixtures?|testdata|unit_tests?|integration_tests?|e2e)/', re.I)
TEST_FILE_RES = (
    re.compile(r'(^|/)test_[^/]+$', re.I),
    re.compile(r'_tests?\.[^/.]+$', re.I),
    re.compile(r'\.test\.[^/.]+$', re.I),
    re.compile(r'\.spec\.[^/.]+$', re.I),
    re.compile(r'(^|/)conftest\.py$', re.I),
)

L3_EXACT_TOKENS = {
    'lock', 'locks', 'mutex', 'mutexes', 'vram', 'gc',
    'auth', 'authn', 'authz',
    'router', 'routers', 'routing',
    'spinlock', 'rwlock', 'filelock', 'flock', 'deadlock',
    'mempool', 'allocator', 'allocators',
}
L3_PREFIXES = (
    'concurren', 'thread', 'atomic', 'cuda', 'ring', 'lifecycle',
    'schedul', 'readypool', 'credential', 'redact', 'desensit', 'dispatch',
    'authenticat', 'authoriz', 'oauth', 'cred',
)
L3_MEMORY_PARTNERS = (
    'gpu', 'vram', 'pool', 'alloc', 'allocation', 'allocations', 'allocator',
    'arena', 'slab', 'ring', 'leak',
)
AUDIT_PUBLIC_SAFETY_RE = re.compile(r'audit[-_]public[-_]safety', re.I)
L2_INFRA_PATTERNS = (
    re.compile(r'(^|/)crontab([/._-]|$)', re.I),
    re.compile(r'(^|/)hooks([/._-]|$)', re.I),
    re.compile(r'(^|/)pre[_-]?bash[_-]?guard([/._-]|$)', re.I),
    re.compile(r'(^|/)pre[_-]?read[_-]?guard([/._-]|$)', re.I),
    re.compile(r'(^|/)post[_-]?compact[_-]?pointer([/._-]|$)', re.I),
    re.compile(r'(^|/)ci[_-]?watch([/._-]|$)', re.I),
    re.compile(r'(^|/)prep[_-]?review[_-]?pack([/._-]|$)', re.I),
    re.compile(r'(^|/)(?:(?:python|cpp)[_-])?static[_-]review([/._-]|$)', re.I),
)

ANCHOR_ORDER = {
    'single': ('common', 'subjects', 'a3', 'a4', 'tiers', 'l1', 'matrix', 'discipline'),
    'a3': ('common', 'subjects', 'a3', 'tiers', 'matrix', 'discipline'),
    'a4': ('common', 'subjects', 'a4', 'tiers', 'matrix', 'discipline'),
}


def run(cmd, cwd, timeout=30):
    return subprocess.run([str(x) for x in cmd], cwd=cwd, capture_output=True,
                          timeout=timeout, check=False)


def git(repo, *args):
    result = run(['git', '--no-pager', '-C', repo, *args], cwd=repo)
    if result.returncode:
        raise ValueError(result.stderr.decode('utf-8', 'replace').strip())
    return result.stdout


def text(data):
    return data.decode('utf-8', 'replace')


def is_doc(path):
    norm = str(path).replace('\\', '/')
    name = norm.rsplit('/', 1)[-1]
    if PROD_TXT_RE.search(norm):
        return False
    suffix = Path(name).suffix.lower()
    if suffix in DOC_SUFFIXES:
        return True
    if suffix == '.txt':
        return bool(DOC_DIR_RE.search(norm)) or name.upper() in DOC_TXT_NAMES
    return suffix == '' and name.upper() in DOC_STEMS


def is_test(path):
    norm = str(path).replace('\\', '/')
    if PROD_TXT_RE.search(norm):
        return False
    if TEST_DIR_RE.search(norm):
        return True
    return any(pattern.search(norm) for pattern in TEST_FILE_RES)


def _is_prod_path(path):
    return not is_doc(path) and not is_test(path)


def classify_row(row):
    path = row.get('path') or ''
    old = row.get('old_path')
    candidates = [path] + ([old] if old else [])
    if any(_is_prod_path(p) for p in candidates):
        return 'prod'
    if any(is_test(p) for p in candidates):
        return 'test'
    if any(is_doc(p) for p in candidates):
        return 'doc'
    return 'prod'


def classify_rows(rows):
    prod_files, test_files, doc_files = [], [], []
    for row in rows:
        category = classify_row(row)
        if category == 'prod':
            prod_files.append(row)
        elif category == 'test':
            test_files.append(row)
        else:
            doc_files.append(row)
    prod_files_count = len(prod_files)
    prod_added = sum(int(r.get('added', 0) or 0) for r in prod_files)
    prod_deleted = sum(int(r.get('deleted', 0) or 0) for r in prod_files)
    doc_only = bool(rows) and prod_files_count == 0 and len(test_files) == 0 and len(doc_files) > 0
    test_only = bool(rows) and prod_files_count == 0 and len(test_files) > 0
    pure_delete = bool(prod_files) and all(
        int(r.get('added', 0) or 0) == 0
        and not r.get('binary', False)
        and (int(r.get('deleted', 0) or 0) > 0 or r.get('kind') == 'deleted')
        for r in prod_files)
    return {
        'prod_files': prod_files,
        'test_files': test_files,
        'doc_files': doc_files,
        'prod_files_count': prod_files_count,
        'prod_added': prod_added,
        'prod_deleted': prod_deleted,
        'test_files_count': len(test_files),
        'doc_files_count': len(doc_files),
        'test_only': test_only,
        'doc_only': doc_only,
        'pure_delete': pure_delete,
    }


def _split_camel(value):
    value = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', value)
    return re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', value)


def path_tokens(path):
    norm = str(path).replace('\\', '/')
    tokens = []
    for part in re.split(r'[_.\-/]+', norm):
        if not part:
            continue
        for chunk in _split_camel(part).split():
            if chunk:
                tokens.append(chunk.lower())
    return tokens


def _l3_token_match(token):
    return token in L3_EXACT_TOKENS or token.startswith(L3_PREFIXES)


def l3_hits(path):
    hits = []
    tokens = path_tokens(path)
    for token in tokens:
        if _l3_token_match(token):
            hits.append(token)
    if 'memory' in tokens:
        for partner in L3_MEMORY_PARTNERS:
            if partner in tokens:
                hits.append(f'memory+{partner}')
                break
    if not hits:
        for index in range(len(tokens) - 1):
            if tokens[index] == 'ready' and tokens[index + 1] == 'pool':
                hits.append('readypool')
                break
    if AUDIT_PUBLIC_SAFETY_RE.search(str(path).replace('\\', '/')):
        hits.append('audit-public-safety')
    return sorted(set(hits))


def _l3_risks_for_rows(prod_files):
    risks = []
    for row in prod_files:
        for key in ('path', 'old_path'):
            name = row.get(key)
            if not name:
                continue
            hits = l3_hits(name)
            if hits:
                risks.append(f"{name} [{', '.join(hits)}]")
    return sorted(set(risks))


def _l2_infra_for_rows(prod_files):
    hits = []
    for row in prod_files:
        old = row.get('old_path')
        new = row.get('path') or ''
        if old and _is_prod_path(old) and not _is_prod_path(new):
            hits.append(f'{old} -> {new} [prod to non-prod rename]')
        for key in ('path', 'old_path'):
            name = row.get(key)
            if not name:
                continue
            norm = str(name).replace('\\', '/')
            for pattern in L2_INFRA_PATTERNS:
                if pattern.search(norm):
                    hits.append(name)
                    break
    return sorted(set(hits))


def changed_files(repo, base, head):
    names = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--name-status', '-z', '-M', base, head, '--').split(b'\0')
    rows = []
    i = 0
    while i < len(names) and names[i]:
        status = text(names[i]); i += 1
        old = text(names[i]); i += 1
        path = old
        if status.startswith(('R', 'C')):
            path = text(names[i]); i += 1
        kind = {'A': 'added', 'D': 'deleted', 'R': 'renamed'}.get(status[0], 'modified')
        rows.append({'path': path, 'old_path': old if path != old else None,
                     'status': status, 'kind': kind})
    nums = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--numstat', '-z', '-M', base, head, '--').split(b'\0')
    counts = {}
    i = 0
    while i < len(nums) and nums[i]:
        a, d, path = nums[i].split(b'\t', 2); i += 1
        if not path:  # NUL rename form: counts<TAB><NUL>old<NUL>new<NUL>
            path = nums[i + 1]; i += 2
        counts[text(path)] = (int(a) if a != b'-' else 0, int(d) if d != b'-' else 0, a == b'-')
    for row in rows:
        a, d, binary = counts.get(row['path'], (0, 0, False))
        row.update(added=a, deleted=d, binary=binary)
    adds = sum(a for a, _, _ in counts.values())
    deletes = sum(d for _, d, _ in counts.values())
    stats = {k: sum(r['kind'] == k for r in rows)
             for k in ('added', 'modified', 'renamed', 'deleted')}
    stats.update(files=len(rows), added_lines=adds, deleted_lines=deletes,
                 changed_lines=adds + deletes, net_lines=adds - deletes)
    return rows, stats


def level_hint(rows, stats=None, mode='full'):
    stats = stats or {}
    cls = classify_rows(rows)
    prod_files = cls['prod_files']
    l3_risks = _l3_risks_for_rows(prod_files)
    l2_infra_paths = _l2_infra_for_rows(prod_files)
    total_added = stats.get('added_lines')
    if total_added is None:
        total_added = sum(int(r.get('added', 0) or 0) for r in rows)
    total_deleted = stats.get('deleted_lines')
    if total_deleted is None:
        total_deleted = sum(int(r.get('deleted', 0) or 0) for r in rows)
    reasons = [
        f"{len(rows)} files, +{total_added}/-{total_deleted} lines (net {total_added - total_deleted})",
        f"prod: {cls['prod_files_count']} files, prod_added={cls['prod_added']}, "
        f"prod_deleted={cls['prod_deleted']}; test={cls['test_files_count']}, doc={cls['doc_files_count']}",
    ]
    level = 'L1'
    added_prod = any(r.get('kind') == 'added' for r in prod_files)
    if not rows:
        reasons.append('empty diff -> L1')
    elif cls['doc_only']:
        reasons.append('doc_only -> L1')
    elif cls['test_only']:
        reasons.append('test_only -> L1')
    elif l3_risks or cls['prod_added'] > 800 or cls['prod_files_count'] > 15:
        level = 'L3'
        if l3_risks:
            reasons.append('L3 risk paths: ' + ', '.join(l3_risks))
        if cls['prod_added'] > 800:
            reasons.append(f"prod_added > 800 ({cls['prod_added']})")
        if cls['prod_files_count'] > 15:
            reasons.append(f"prod_files_count > 15 ({cls['prod_files_count']})")
    elif l2_infra_paths:
        level = 'L2'
        reasons.append('L2 infra paths: ' + ', '.join(l2_infra_paths))
    elif (mode == 'incremental' and cls['prod_added'] <= 200
          and not added_prod):
        level = 'L1 (incremental)'
        reasons.append('incremental <= 200 prod_added, no added prod files, no L2 infra/rename -> L1 (incremental)')
    elif (cls['prod_files_count'] >= 2 or cls['prod_added'] > 80
          or (mode == 'incremental' and added_prod)):
        level = 'L2'
        if cls['prod_files_count'] >= 2:
            reasons.append(f"prod_files_count >= 2 ({cls['prod_files_count']})")
        if cls['prod_added'] > 80:
            reasons.append(f"prod_added > 80 ({cls['prod_added']})")
        if mode == 'incremental' and added_prod:
            reasons.append('incremental change adds production file -> L2')
    else:
        reasons.append('isolated single prod file <= 80 prod_added without risk paths -> L1')
    return {
        'level': level,
        'reasons': reasons,
        'advisory_only': True,
        'l3_risks': l3_risks,
        'l2_infra_paths': l2_infra_paths,
    }


def _matcher_name_hit(name, matcher):
    if any(part in name for part in matcher.get('substrings') or ()):
        return True
    tokens = {token for token in re.split(r'[^a-z0-9]+', name) if token}
    return any(token in tokens for token in matcher.get('tokens') or ())


def detect_profile(repo, matchers=None, sections=None):
    matchers = _sanitize_profile_matchers(PROFILE_MATCHERS if matchers is None else matchers)
    sections = _sanitize_profile_sections(PROFILE_SECTIONS if sections is None else sections)
    repo = Path(repo)
    names = [repo.name.lower()]
    parent_name = repo.parent.name.lower() if repo.parent else ''
    if parent_name:
        names.append(parent_name)
    for name in names:
        for matcher in matchers:
            profile = matcher.get('profile')
            if profile not in sections:
                continue
            if _matcher_name_hit(name, matcher):
                return profile
    return 'none'


def load_protocol(role, path):
    info = {
        'path': str(path),
        'sha256': None,
        'anchors_loaded': [],
        'missing_anchors': [],
        'degraded': False,
        'errors': [],
        'sections': {},
    }
    if role == 'none':
        return info
    requested = ANCHOR_ORDER.get(role, ())
    try:
        raw = path.read_bytes()
    except OSError as exc:
        info['degraded'] = True
        info['missing_anchors'] = list(requested)
        info['errors'].append(f'protocol file unavailable: {path} ({type(exc).__name__})')
        return info
    info['sha256'] = hashlib.sha256(raw).hexdigest()[:8]
    try:
        content = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        info['degraded'] = True
        info['missing_anchors'] = list(requested)
        info['errors'].append(f'protocol file not valid UTF-8: {path} ({exc})')
        return info
    positions = {}
    errors = []
    for name in requested:
        start_re = re.compile(r'<!--\s*review:' + re.escape(name) + r':start\s*-->')
        end_re = re.compile(r'<!--\s*review:' + re.escape(name) + r':end\s*-->')
        starts = list(start_re.finditer(content))
        ends = list(end_re.finditer(content))
        if not starts and not ends:
            errors.append(f'missing anchor: {name}')
            continue
        if len(starts) != 1 or len(ends) != 1:
            if len(starts) > 1 or len(ends) > 1:
                errors.append(f'duplicate anchor: {name} (start={len(starts)}, end={len(ends)})')
            else:
                errors.append(f'incomplete anchor: {name} (start={len(starts)}, end={len(ends)})')
            continue
        start, end = starts[0], ends[0]
        if start.end() > end.start():
            errors.append(f'out-of-order anchor: {name}')
            continue
        positions[name] = (start.end(), end.start())
    order_names = sorted(positions, key=lambda key: positions[key][0])
    bad = set()
    for index, left in enumerate(order_names):
        for right in order_names[index + 1:]:
            if positions[left][1] > positions[right][0]:
                errors.append(f'overlapping anchor pair: {left}, {right}')
                bad.update((left, right))
    for name in bad:
        positions.pop(name, None)
    for name in requested:
        if name in positions:
            start, end = positions[name]
            info['sections'][name] = content[start:end]
            info['anchors_loaded'].append(name)
    info['missing_anchors'] = [name for name in requested if name not in info['sections']]
    info['errors'] = errors
    info['degraded'] = bool(info['missing_anchors'] or errors)
    return info


def _anchors_meta(protocol):
    return {key: value for key, value in protocol.items() if key != 'sections'}


def load_reality_profile(profile_path, role, profile, repo, sections=None, matchers=None):
    path = Path(profile_path)
    info = {
        'path': str(path),
        'profile': 'none',
        'matched': False,
        'sha256': None,
        'section_sha256': None,
        'degraded': False,
        'errors': [],
        'section': None,
    }
    if role not in ('a4', 'single'):
        return info
    resolved_sections = _sanitize_profile_sections(PROFILE_SECTIONS if sections is None else sections)
    resolved = (detect_profile(repo, matchers=matchers, sections=resolved_sections)
                if profile == 'auto' else profile)
    info['profile'] = resolved
    if resolved == 'none':
        return info
    heading = resolved_sections.get(resolved)
    if not heading:
        info['degraded'] = True
        info['errors'].append(f'unknown profile section mapping: {resolved}')
        return info
    try:
        raw = path.read_bytes()
    except OSError as exc:
        info['degraded'] = True
        info['errors'].append(f'reality profile file unavailable: {path} ({type(exc).__name__})')
        return info
    info['sha256'] = hashlib.sha256(raw).hexdigest()[:8]
    try:
        content = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        info['degraded'] = True
        info['errors'].append(f'reality profile file not valid UTF-8: {path} ({exc})')
        return info
    match = re.search(r'(?m)^' + re.escape(heading), content)
    if not match:
        info['degraded'] = True
        info['errors'].append(f'reality profile section heading missing: {heading} in {path}')
        return info
    next_match = re.search(r'(?m)^## ', content[match.end():])
    end = match.end() + next_match.start() if next_match else len(content)
    section = content[match.start():end]
    if not section.strip():
        info['degraded'] = True
        info['errors'].append(f'reality profile section empty: {heading} in {path}')
        return info
    info['section'] = section
    info['section_sha256'] = hashlib.sha256(section.encode('utf-8')).hexdigest()[:8]
    info['matched'] = True
    return info


def _profile_meta(profile):
    return {
        'path': profile.get('path'),
        'matched': bool(profile.get('matched', False)),
        'sha256': profile.get('sha256'),
        'section_sha256': profile.get('section_sha256'),
        'degraded': bool(profile.get('degraded', False)),
        'errors': list(profile.get('errors') or []),
    }


def snapshot(repo, head, dest):
    """Materialize exact tracked regular blobs, never checkout or execute target code."""
    entries = []
    unsupported = []
    for record in git(repo, 'ls-tree', '-rz', '--full-tree', head).split(b'\0'):
        if not record:
            continue
        meta, path = record.split(b'\t', 1)
        mode, kind, sha = meta.split()
        if kind != b'blob' or mode == b'120000':
            unsupported.append(text(path)); continue
        entries.append((mode, sha, text(path)))
    batch = subprocess.run(['git', '-C', str(repo), 'cat-file', '--batch'],
                           input=b''.join(sha + b'\n' for _, sha, _ in entries),
                           capture_output=True, timeout=120, check=True, cwd=dest)
    data = batch.stdout
    pos = 0
    for mode, _, name in entries:
        end = data.index(b'\n', pos)
        size = int(data[pos:end].split()[-1]); pos = end + 1
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data[pos:pos + size]); pos += size + 1
        path.chmod(int(mode, 8) & 0o777)
    return unsupported


def architecture(source, rows):
    paths = set()
    root_rule = 'AGENTS.md' if (source / 'AGENTS.md').is_file() else 'CLAUDE.md'
    paths.add(root_rule)
    for row in rows:
        for name in (row['path'], row['old_path']):
            if not name:
                continue
            parent = Path(name).parent
            while parent != Path('.'):
                paths.add((parent / 'AGENTS.md').as_posix()); parent = parent.parent
    if any(is_test(r['path']) for r in rows):
        paths.add('tests/AGENTS.md')
    blocks = []
    for name in sorted(paths):
        path = source / name
        if path.is_file():
            lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
            blocks.append(f'### {name} ({len(lines)} lines; first ≤40)\n' + '\n'.join(lines[:40]))
    return '\n\n'.join(blocks) or '(no applicable AGENTS.md / CLAUDE.md in HEAD)'


def neighborhood(source, rows):
    dirs = set()
    for row in rows:
        if row['kind'] not in ('added', 'renamed'):
            continue
        parent = Path(row['path']).parent
        dirs.add(parent)
        for ancestor in [parent, *parent.parents]:
            for name in ('utils', 'common'):
                if (source / ancestor / name).is_dir():
                    dirs.add(ancestor / name)
    # Also discover shared utilities elsewhere in the tracked repository tree.
    if dirs:
        dirs.update(p.relative_to(source) for p in source.rglob('*')
                    if p.is_dir() and p.name in ('utils', 'common'))
    blocks = []
    for directory in sorted(dirs):
        path = source / directory
        files = sorted(p.name + ('/' if p.is_dir() else '') for p in path.iterdir()) if path.is_dir() else []
        blocks.append(f'{directory.as_posix()}/ ({len(files)} entries): ' + ', '.join(files[:40]) +
                      (f' … +{len(files)-40}' if len(files) > 40 else ''))
    return '\n'.join(blocks) or '(not triggered: no added/renamed file)'


def topology(source, rows):
    if not REPOMAP.is_file():
        return 'skipped: repomap.py missing'
    blocks = []
    directories = sorted({Path(r['path']).parent for r in rows})
    for directory in directories[:6]:
        if not (source / directory).is_dir():
            continue
        try:
            result = run([sys.executable, '-I', '-B', REPOMAP, '--root', source / directory,
                          '--budget-tokens', '500', '--max-files', '120'], source, timeout=20)
            output = text(result.stdout if result.returncode == 0 else result.stderr)
            # repomap reports time and temporary source paths: strip nondeterministic telemetry.
            output = output.replace(str(source), 'HEAD')
            output = re.sub(r' \| elapsed=\d+ms', '', output)
            blocks.append(f'{directory.as_posix()}:\n' + output)
        except (OSError, subprocess.TimeoutExpired) as exc:
            blocks.append(f'{directory.as_posix()}: degraded: {type(exc).__name__}')
    if len(directories) > 6:
        blocks.append(f'{len(directories)-6} directories omitted; inspect diff.patch / HEAD paths')
    return '\n'.join(blocks) or '(no surviving changed directory)'


def static_review(repo, source, out, base, head, rows, skip, unsupported):
    entry = STATIC_ROOT / 'scripts/diff/collect_evidence.py'
    card = STATIC_ROOT / 'scripts/diff/mr_fact_card.py'
    if skip or not any((r['path'].endswith('.py') or (r['old_path'] or '').endswith('.py')) for r in rows):
        return {'status': 'skipped', 'reason': '--skip-static or no Python changes'}
    if not STATIC_PYTHON.is_file() or not entry.is_file() or not card.is_file():
        return {'status': 'skipped', 'reason': 'analysis Python / complete skill entry missing'}
    if unsupported:
        return {'status': 'rejected', 'exit_code': 2, 'summary': 'unsupported HEAD symlink/submodule: ' + ', '.join(unsupported)}
    evidence, facts = out / 'static-evidence', out / 'static-card'
    stages = []
    for script, args in [(entry, ['--source', source, '--output', evidence]),
                         (card, ['--evidence', evidence, '--output', facts])]:
        command = [STATIC_PYTHON, '-I', '-B', script, '--repo', repo,
                   '--base', base, '--head', head, '--source-root', '.', *args]
        try:
            result = run(command, source.parent, timeout=300)
            rc, stdout, stderr = result.returncode, text(result.stdout), text(result.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            rc, stdout, stderr = 1, '', str(exc)
        log = out / (script.stem + '.log')
        log.write_text(stdout + '\n' + stderr, encoding='utf-8')
        stages.append({'entry': str(script), 'exit_code': rc, 'log': str(log)})
        if rc == 2:
            break
    rc = 2 if any(s['exit_code'] == 2 for s in stages) else (1 if any(s['exit_code'] != 0 for s in stages) else 0)
    return {'status': 'complete' if rc == 0 else 'partial' if rc == 1 else 'rejected',
            'exit_code': rc, 'stages': stages, 'output_paths': [str(evidence), str(facts)],
            'summary': ('限定静态流程完整；不证明无缺陷' if rc == 0 else
                        '仅部分静态证据，禁下负面结论' if rc == 1 else '身份/契约失配，拒收')}


def _utf8_len(value):
    return len(value.encode('utf-8'))


def _utf8_prefix(value, limit):
    if limit <= 0:
        return ''
    data = value.encode('utf-8')
    if len(data) <= limit:
        return value
    return data[:limit].decode('utf-8', 'ignore')


def _cap_text_with_pointer(text, pointer, limit):
    if _utf8_len(text) <= limit:
        return text
    if _utf8_len(pointer) >= limit:
        return _utf8_prefix(pointer, limit)
    return _utf8_prefix(text, limit - _utf8_len(pointer)) + pointer


def _scope_triage_line(manifest, out):
    verdict = out / 'verdict.json'
    scope = manifest.get('scope')
    if scope == 'small':
        triage = '直接筛掉全部 P2/P3（不输出、不展开、不修、不进 R2/R3）'
    else:
        triage = '仅本次引入 P0/P1 阻断；P2/P3 最多保留 ≤5 条单行清单供 Owner 过目，严禁进入 R2/R3 自动返审'
    if manifest.get('role') == 'a3':
        return (f'- P2/P3 分流（scope={scope or "unset"}）：{triage}；'
                'A3 盲审仅写各自 findings-*.md，严禁写 verdict.json。')
    return (f'- P2/P3 分流（scope={scope or "unset"}）：{triage}，结束必须写 {verdict}'
            f'（{{"p0": int, "p1": int, "blocking": bool, "p2_count": int, "summary": "..."}}）；'
            'blocking = (p0 > 0 or p1 > 0 or ESCALATE_TO_L2 or REJECT_DESIGN)。')


def _core_header(manifest, out):
    manifest_path = out / 'manifest.json'
    gate_reason = _cap_text_with_pointer(
        str(manifest['gate_reason']),
        f' … [截断；完整信息：{manifest_path}]',
        GATE_REASON_LIMIT,
    )
    static_display = _cap_text_with_pointer(
        json.dumps(manifest['static_review'], ensure_ascii=False),
        f' [截断；完整信息：{manifest_path}]',
        STATIC_RENDER_LIMIT,
    )
    level_hint = manifest['level_hint']
    lines = [
        '# A0 Review Pack',
        f"本次验证范围：{manifest['mode']} BASE..HEAD；整 MR 语义基准 SHA：{manifest['base_sha']}",
        f"- BASE: {manifest['base_sha']}",
        f"- HEAD: {manifest['head_sha']}",
        f"- merge-base: {manifest['merge_base']}",
        f"- Gate: **{manifest['gate']}** — {gate_reason}",
        f"- Level: {manifest['effective_level']}（level_hint: {level_hint['level']}；advisory only）",
        f"- Role: {manifest['role']}",
    ]
    protocol = manifest.get('protocol') or {}
    if manifest['role'] != 'none':
        sha = protocol.get('sha256') or 'unavailable'
        degraded = 'yes' if protocol.get('degraded') else 'no'
        lines.append(f"- Protocol: {protocol.get('path', '')} sha256={sha} degraded={degraded}")
    else:
        lines.append('- Protocol: (not requested; role=none)')
    reality = manifest.get('reality_profile') or {}
    if manifest['role'] == 'a3':
        lines.append('- 线上画像提示：依赖线上拓扑/概率的发现标 `PLAUSIBLE` 交 A4 对照 '
                     '`production-reality-profile.md` 核对，A3 不必全量读取画像。')
    elif manifest['role'] in ('a4', 'single'):
        profile = manifest.get('profile') or 'none'
        if profile != 'none':
            sha = reality.get('sha256') or 'unavailable'
            section_sha = reality.get('section_sha256') or 'unavailable'
            degraded = 'yes' if reality.get('degraded') else 'no'
            lines.append(f"- Profile: {profile} sha256={sha} section_sha256={section_sha} degraded={degraded}")
        else:
            lines.append('- Profile: none')
    lines.append(_scope_triage_line(manifest, out))
    lines.append(f"- Static: {static_display}")
    lines.append('- 恢复建议：空 diff 请重新选择 BASE/HEAD；冲突请先解决并提交；static exit 2 请修复身份/契约后重采。')
    lines.append('- 未验证边界：静态拓扑不是调用绑定证明；未运行目标代码/CI，不代替 A3/A4 语义审查。')
    lines.append(f"- 完整产物：{out / 'manifest.json'}；{out / 'diff.patch'}；{out / 'architecture.md'}；"
                 f"{out / 'topology.md'}；{out / 'neighborhood.md'}")
    return '\n'.join(lines) + '\n'


def _protocol_block(manifest, protocol):
    role = manifest['role']
    if role == 'none':
        return ''
    info = protocol or {}
    sections = info.get('sections') or {}
    requested = ANCHOR_ORDER.get(role, ())
    path = info.get('path') or ''
    sha = info.get('sha256') or 'unavailable'
    parts = [f"\n## Protocol Sections（role={role}；锚点原文 100% 内联；sha256={sha}）\n"]
    if info.get('degraded'):
        problems = '; '.join(info.get('errors') or []) or ('missing anchors: ' + ', '.join(requested))
        parts.append(f"\n> [降级提示] 协议原文提取不完整：{problems}；原文文件：{path}\n")
    for name in requested:
        if name in sections:
            parts.append(sections[name])
        else:
            parts.append(f"\n[协议原文缺失：锚点 {name}；原文文件：{path}]\n")
    return ''.join(parts)


def _profile_block(manifest, profile):
    if manifest['role'] not in ('a4', 'single'):
        return ''
    info = profile or {}
    profile_name = info.get('profile') or 'none'
    if profile_name == 'none':
        return ''
    path = info.get('path') or ''
    if info.get('degraded'):
        problems = '; '.join(info.get('errors') or []) or 'profile unavailable'
        return (f"\n## Single-repo Reality Profile（{profile_name}；降级）\n"
                f"> [降级提示] 单仓线上画像提取失败：{problems}；原文文件：{path}\n")
    section = info.get('section')
    if not section:
        return (f"\n## Single-repo Reality Profile（{profile_name}；降级）\n"
                f"> [降级提示] 单仓线上画像内容为空；原文文件：{path}\n")
    sha = info.get('sha256') or 'unavailable'
    section_sha = info.get('section_sha256') or 'unavailable'
    return (f"\n## Single-repo Reality Profile（{profile_name}；sha256={sha}；"
            f"section_sha256={section_sha}）\n{section}\n")


def _files_block(manifest, out):
    files = '\n'.join(f"- {r['status']} {r['path']}" for r in manifest['changed_files'])
    return f"\n## Changed files\n{files}\n完整清单：{out / 'manifest.json'}\n"


def _elastic_full(title, content):
    return f"\n## {title}\n{content}\n"


def _elastic_folded(title, out, artifact):
    return f"\n## {title}\n[预算折叠；完整原文：{out / artifact}]\n"


def _cap_section(title, content, artifact, limit):
    full = _elastic_full(title, content)
    if _utf8_len(full) <= limit:
        return full, _utf8_len(content)
    header = f'\n## {title}\n'
    pointer = f'\n[截断；完整原文：{artifact}]\n'
    available = limit - _utf8_len(header)
    if available <= 0:
        return _utf8_prefix(header, limit), 0
    if _utf8_len(pointer) >= available:
        return header + _utf8_prefix(pointer, available), 0
    body = _utf8_prefix(content, available - _utf8_len(pointer))
    return header + body + pointer, _utf8_len(body)


def render_pack(manifest, out, arch='', topo='', neighbors='', protocol=None, profile=None):
    core = _core_header(manifest, out)
    protocol_block = _protocol_block(manifest, protocol)
    profile_block = _profile_block(manifest, profile)
    arch_block = ''
    if arch:
        arch_block = _cap_section('[always:arch]', arch, out / 'architecture.md', ARCH_RENDER_LIMIT)[0]
    files_block = _files_block(manifest, out)
    guaranteed = core + protocol_block + profile_block + arch_block + files_block
    if _utf8_len(guaranteed) > PACK_LIMIT:
        guaranteed += '\n> [预算提示] 保底原文超 32KiB 目标预算；已保留全部保底原文，较长弹性节折叠为指针。\n'
    remaining = PACK_LIMIT - _utf8_len(guaranteed)
    sections = []
    if topo:
        sections.append(('邻域拓扑', topo, 'topology.md', TOPO_RENDER_LIMIT, True))
    if neighbors:
        sections.append(('新增/改名邻域 3 问目录证据', neighbors, 'neighborhood.md', NEIGHBORS_RENDER_LIMIT, False))
    if not sections:
        return guaranteed
    options_per_section = []
    for title, content, artifact, limit, is_topo in sections:
        full_text, retained = _cap_section(title, content, out / artifact, limit)
        folded_text = _elastic_folded(title, out, artifact)
        if _utf8_len(folded_text) >= _utf8_len(full_text):
            opts = [('full', full_text, retained, True)]
        else:
            opts = [('full', full_text, retained, True), ('fold', folded_text, 0, False)]
        options_per_section.append((is_topo, opts))
    combos = []
    if len(options_per_section) == 1:
        is_topo, options = options_per_section[0]
        for _, text, retained, full_flag in options:
            combos.append({
                'text': text,
                'bytes': _utf8_len(text),
                'retained': retained,
                'topo_full': bool(is_topo and full_flag),
            })
    else:
        topo_is, topo_options = options_per_section[0]
        _, neighbors_options = options_per_section[1]
        for topo_opt in topo_options:
            for neighbors_opt in neighbors_options:
                text = topo_opt[1] + neighbors_opt[1]
                combos.append({
                    'text': text,
                    'bytes': _utf8_len(text),
                    'retained': topo_opt[2] + neighbors_opt[2],
                    'topo_full': bool(topo_is and topo_opt[3]),
                })
    feasible = [combo for combo in combos if combo['bytes'] <= remaining]
    if feasible:
        chosen = max(feasible, key=lambda combo: (combo['retained'], 1 if combo['topo_full'] else 0))
    else:
        chosen = min(combos, key=lambda combo: (
            combo['bytes'], -combo['retained'], 0 if combo['topo_full'] else 1))
    return guaranteed + chosen['text']


def render_role_copy(out, role):
    out = Path(out).expanduser().resolve()
    m = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
    repo = Path(m.get('repo') or '.')
    prof = m.get('profile') if m.get('profile') not in (None, 'none') else 'auto'
    protocol = load_protocol(role, PROTOCOL_FILE)
    profile = load_reality_profile(REALITY_PROFILE_FILE, role, prof, repo)
    m = dict(m, role=role, profile=profile.get('profile', 'none'),
             protocol=_anchors_meta(protocol), reality_profile=_profile_meta(profile))
    read = lambda name: (out / name).read_text(encoding='utf-8', errors='replace') if (out / name).is_file() else ''
    text = render_pack(m, out, read('architecture.md'), read('topology.md'), read('neighborhood.md'), protocol, profile)
    target = out / f'review-pack-{role}.md'
    target.write_text(text, encoding='utf-8')
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path)
    parser.add_argument('--base')
    parser.add_argument('--head', default='HEAD')
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--mode', choices=['full', 'incremental'], default='full')
    parser.add_argument('--skip-static', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--level', choices=['auto', 'L1', 'L2', 'L3'], default='auto')
    parser.add_argument('--scope', choices=['small', 'medium', 'large'], default=None)
    parser.add_argument('--max-net', type=int, default=None)
    parser.add_argument('--no-bloat-gate', action='store_true')
    parser.add_argument('--role', choices=['none', 'single', 'a3', 'a4'], default='none')
    parser.add_argument('--render-role-only', action='store_true')
    parser.add_argument('--profile', default='auto',
                        help='Profile name from local-profile.json, auto, or none')
    parser.add_argument('--protocol-file', type=Path, default=None,
                        help='Override code-review-protocol.md path')
    parser.add_argument('--profile-file', type=Path, default=None,
                        help='Override production-reality-profile.md path')
    parser.add_argument('--repomap', type=Path, default=None,
                        help='Override repomap.py path (default: env ORCA_REPOMAP or sibling)')
    parser.add_argument('--static-python', type=Path, default=None,
                        help='Override analysis Python path (default: env STATIC_REVIEW_PYTHON)')
    parser.add_argument('--static-root', type=Path, default=None,
                        help='Override static-review skill root (default: env STATIC_REVIEW_ROOT)')
    args = parser.parse_args(argv)
    if args.profile not in ('auto', 'none') and args.profile not in PROFILE_SECTIONS:
        available = ', '.join(sorted(PROFILE_SECTIONS)) or '(none configured)'
        parser.error(
            f"invalid --profile {args.profile!r}; choose auto, none, or one of: {available}; "
            "configure profile_sections in local-profile.json"
        )
    global REPOMAP, STATIC_PYTHON, STATIC_ROOT, PROTOCOL_FILE, REALITY_PROFILE_FILE
    if args.repomap is not None:
        REPOMAP = args.repomap.expanduser()
    if args.static_python is not None:
        STATIC_PYTHON = args.static_python.expanduser()
    if args.static_root is not None:
        STATIC_ROOT = args.static_root.expanduser()
    if args.protocol_file is not None:
        PROTOCOL_FILE = args.protocol_file.expanduser()
    if args.profile_file is not None:
        REALITY_PROFILE_FILE = args.profile_file.expanduser()
    if args.render_role_only:
        if args.role not in ('a4', 'single'):
            parser.error('--render-role-only requires --role a4 or single')
        render_role_copy(args.out, args.role)
        return 0
    if args.repo is None or not args.base:
        parser.error('--repo and --base are required')
    repo, out = args.repo.expanduser().resolve(), args.out.expanduser().resolve()
    try:
        root = Path(text(git(repo, 'rev-parse', '--show-toplevel')).strip()).resolve()
        if out == root or root in out.parents:
            raise ValueError('--out must be outside the repository (read-only workspace)')
        repo = root
        base = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.base + '^{commit}')).strip()
        head = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.head + '^{commit}')).strip()
        merge = text(git(repo, 'merge-base', base, head)).strip()
        rows, stats = changed_files(repo, base, head)
        patch = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--binary', '-M', base, head, '--')
        gate, reason = 'PASS', 'snapshot accepted; semantic review still required'
        if not rows:
            gate, reason = 'REJECT_EMPTY', 'BASE..HEAD contains no changed files'
        elif ((args.head == 'HEAD' and git(repo, 'ls-files', '-u')) or
              re.search(rb'^[+ ]\s*(?:<<<<<<<|>>>>>>>)', patch, re.M)):
            gate, reason = 'REJECT_CONFLICT', 'unmerged index or conflict markers in HEAD diff'
        out.mkdir(parents=True, exist_ok=True)
        (out / 'diff.patch').write_bytes(patch)
        arch = topo = neighbors = ''
        static = {'status': 'skipped', 'reason': 'pre-entry gate rejected'}
        if gate == 'PASS':
            with tempfile.TemporaryDirectory(prefix='review-head-', dir=out) as tmp:
                source = Path(tmp)
                unsupported = snapshot(repo, head, source)
                arch, topo, neighbors = architecture(source, rows), topology(source, rows), neighborhood(source, rows)
                static = static_review(repo, source, out, base, head, rows, args.skip_static, unsupported)
            if static.get('exit_code') == 2:
                gate, reason = 'REJECT_STATIC_EXIT2', static['summary']
        for name, content in [('architecture.md', arch), ('topology.md', topo), ('neighborhood.md', neighbors)]:
            (out / name).write_text(content, encoding='utf-8')
        cls = classify_rows(rows)
        hint = level_hint(rows, stats, args.mode)
        effective_level = hint['level'].split()[0] if args.level == 'auto' else args.level
        protocol_full = load_protocol(args.role, PROTOCOL_FILE)
        profile_full = load_reality_profile(REALITY_PROFILE_FILE, args.role, args.profile, repo)
        manifest = {
            'repo': str(repo),
            'base_sha': base, 'head_sha': head, 'merge_base': merge, 'mode': args.mode,
            'scope': args.scope,
            'gate': gate, 'gate_reason': reason,
            'effective_level': effective_level,
            'role': args.role,
            'profile': profile_full.get('profile', 'none'),
            'prod_files_count': cls['prod_files_count'],
            'prod_added': cls['prod_added'],
            'prod_deleted': cls['prod_deleted'],
            'test_files_count': cls['test_files_count'],
            'doc_files_count': cls['doc_files_count'],
            'test_only': cls['test_only'],
            'doc_only': cls['doc_only'],
            'pure_delete': cls['pure_delete'],
            'level_hint': hint,
            'stats': stats,
            'changed_files': rows,
            'static_review': static,
            'protocol': _anchors_meta(protocol_full),
            'reality_profile': _profile_meta(profile_full),
            'artifacts': {n: str(out / n) for n in ('manifest.json', 'review-pack.md', 'diff.patch',
                                                 'architecture.md', 'topology.md', 'neighborhood.md')},
        }
        (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (out / 'review-pack.md').write_text(
            render_pack(manifest, out, arch, topo, neighbors, protocol_full, profile_full),
            encoding='utf-8')
        print(json.dumps(manifest, ensure_ascii=False) if args.json else f'{gate}: {out / "review-pack.md"}')
        try:
            if not os.environ.get('ORCA_PREP_SHADOW_DISABLE'):
                argv = sys.argv[1:]
                passed_scope = any(a == '--scope' or a.startswith('--scope=') for a in argv)
                explicit = passed_scope or '--no-bloat-gate' in argv or any(a == '--max-net' or a.startswith('--max-net=') for a in argv)
                level_flag = next((a.split('=', 1)[1] for a in argv if a.startswith('--level=')), None) or next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == '--level'), None)
                payload = json.dumps({'repo': str(repo), 'base': base, 'head': head, 'a_gate': gate,
                                      'a_level': manifest.get('effective_level'), 'a_level_flag': level_flag,
                                      'argv': argv, 'caller_passed_scope': passed_scope,
                                      'would_reject_missing_scope': not explicit})
                script = Path(os.environ.get('ORCA_PREP_SHADOW_SCRIPT') or Path(__file__).resolve().with_name('prep_review_pack_v2_shadow.py'))
                proc = subprocess.Popen([sys.executable, '-I', '-B', str(script), '--shadow-compare-json', payload],
                                        start_new_session=True, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if os.environ.get('ORCA_PREP_SHADOW_SYNC') == '1':
                    proc.wait(timeout=120)
        except Exception:
            pass
        return 0 if gate == 'PASS' else 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
