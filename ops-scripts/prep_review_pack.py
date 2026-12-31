#!/usr/bin/env python3
"""Read-only, zero-LLM BASE..HEAD review evidence and pre-entry gate (stdlib)."""
import argparse, ast, datetime, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path


def _safe_slug_part(value, fallback='x'):
    text = re.sub(r'[^A-Za-z0-9_-]+', '-', str(value or '')).strip('-_')
    return text[:64] or fallback


def _default_artifact_out(repo_root, base_sha, head_sha):
    repo_name = _safe_slug_part(os.path.basename(os.path.normpath(str(repo_root))), 'repo')
    slug = f"{_safe_slug_part(str(base_sha)[:12], 'base')}-{_safe_slug_part(str(head_sha)[:12], 'head')}"
    return os.path.join(os.path.expanduser('~/.orca/review-artifacts'), repo_name, slug)


def _load_local_profile():
    path = os.environ.get('ORCA_LOCAL_PROFILE')
    if not path:
        sibling = Path(__file__).resolve().with_name('local-profile.json')
        path = str(sibling) if sibling.is_file() else os.path.expanduser('~/.orca/local-profile.json')
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROFILE = _load_local_profile()
def _cfg_section(profile):
    section = profile.get('prep_review_pack')
    return section if isinstance(section, dict) else {}
_CFG = _cfg_section(_PROFILE)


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


def _sanitize_l3_path_patterns(raw):
    if not isinstance(raw, list):
        return ()
    patterns = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get('pattern')
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            patterns.append(re.compile(item, re.I))
        except re.error:
            continue
    return tuple(patterns)


PROFILE_SECTIONS, PROFILE_MATCHERS = _load_profile_config(_PROFILE)


def _cfg_path(*keys):
    for key in keys:
        value = _CFG.get(key)
        if value:
            return Path(str(value)).expanduser()
    return None


REPOMAP = Path(os.environ.get(
    'ORCA_REPOMAP', str(_CFG.get('repomap') or Path(__file__).resolve().with_name('repomap.py'))))
def _default_static_root():
    cands = [Path.home() / 'Workspace' / '.agents' / 'skills' / 'python-static-review',
             Path.home() / '.agents' / 'skills' / 'python-static-review',
             *sorted((Path.home() / '.orca' / 'bot-linked-skills').glob('*/skills/python-static-review'))]
    return next((p for p in cands if (p / 'scripts/diff/mr_fact_card.py').is_file()), cands[0])
def _default_static_python():
    p = Path.home() / '.orca' / 'venvs' / 'static-review-env' / 'bin' / 'python'
    return p if p.is_file() else Path(sys.executable or '/usr/bin/python3')
STATIC_PYTHON = Path(os.environ.get('STATIC_REVIEW_PYTHON') or str(
    _CFG.get('static_python') or _default_static_python())).expanduser()
STATIC_ROOT = Path(os.environ.get('STATIC_REVIEW_ROOT') or str(
    _CFG.get('static_root') or _default_static_root())).expanduser()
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
REVIEW_PACK_MAX_BYTES = 64000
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
# No implicit path-pattern fallback: only explicit local-profile.json l3_path_patterns apply.
DEFAULT_L3_PATH_PATTERNS = ()
L3_PATH_PATTERNS = _sanitize_l3_path_patterns(_CFG.get('l3_path_patterns')) or DEFAULT_L3_PATH_PATTERNS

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


def _bundle_prio(path):
    return (2 if is_doc(path) else (1 if is_test(path) else 0), path)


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
    norm_path = str(path).replace('\\', '/')
    for pattern in L3_PATH_PATTERNS:
        inference_match = pattern.search(norm_path)
        if inference_match:
            label = inference_match.group(1) if pattern.groups and inference_match.group(1) else 'core'
            hits.append(f'inference-{label.lower()}')
    if AUDIT_PUBLIC_SAFETY_RE.search(norm_path):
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


def _ast_drift(repo, base, head, prev_head=None):
    origin = base
    if prev_head:
        try:
            origin = text(git(repo, 'rev-parse', '--verify', '--end-of-options', prev_head + '^{commit}')).strip() or base
        except (OSError, ValueError, subprocess.SubprocessError):
            origin = base
    rows, _ = changed_files(repo, origin, head)
    unchanged = []
    for r in rows:
        path = r.get('path') or ''
        if r.get('status') != 'M' or r.get('old_path') or not path.endswith('.py'):
            continue
        try:
            a = ast.parse(text(git(repo, 'show', f'{origin}:{path}')))
            b = ast.parse(text(git(repo, 'show', f'{head}:{path}')))
            if ast.dump(a, include_attributes=False) == ast.dump(b, include_attributes=False):
                unchanged.append(path)
        except (OSError, ValueError, SyntaxError, subprocess.SubprocessError):
            continue
    return {'ast_unchanged_files': unchanged, 'ast_no_semantic_drift': bool(rows) and len(unchanged) == len(rows)}


def _tmp_test_compat(path):
    if os.environ.get('ORCA_TEST_MODE') == '1':
        return True
    if any((os.environ.get(k) or '').strip().lower() not in ('', '0', 'false', 'off')
           for k in ('PYTEST_CURRENT_TEST', 'UNITTEST')):
        return True
    return bool(re.match(r'^/(?:private/)?tmp/tmp[A-Za-z0-9_]{8}(?:/|$)', path))


def _tmp_path_error(flag, value):
    if value is None:
        return None
    real = os.path.realpath(os.path.abspath(str(value)))
    if (real == '/tmp' or real.startswith('/tmp/') or real == '/private/tmp' or real.startswith('/private/tmp/')) and not _tmp_test_compat(real):
        return f'{flag} 位于禁止的物理 /tmp 路径: {real}；请改用 Workspace/.tmp 或默认 ~/.orca/review-artifacts'
    return None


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


def _git_profile_names(repo):
    names = []
    try:
        result = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--git-common-dir'],
                                capture_output=True, text=True, timeout=5, check=False)
        if result.returncode == 0 and result.stdout.strip():
            common = Path(result.stdout.strip())
            common = (common if common.is_absolute() else Path(repo) / common).resolve()
            name = common.parent.name if common.name == '.git' else common.name
            if name.endswith('.git'):
                name = name[:-4]
            if name:
                names.append(name.lower())
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run(['git', '-C', str(repo), 'config', '--get', 'remote.origin.url'],
                                capture_output=True, text=True, timeout=5, check=False)
        url = result.stdout.strip() if result.returncode == 0 else ''
        if url:
            base = url.rstrip('/').rsplit('/', 1)[-1].rsplit(':', 1)[-1]
            if base.endswith('.git'):
                base = base[:-4]
            if base:
                names.append(base.lower())
    except (OSError, subprocess.SubprocessError):
        pass
    return names


def _profile_from_names(names, matchers, sections):
    for name in names:
        for matcher in matchers:
            profile = matcher.get('profile')
            if profile not in sections:
                continue
            if _matcher_name_hit(name, matcher):
                return profile
    return None


def detect_profile(repo, matchers=None, sections=None):
    matchers = _sanitize_profile_matchers(PROFILE_MATCHERS if matchers is None else matchers)
    sections = _sanitize_profile_sections(PROFILE_SECTIONS if sections is None else sections)
    repo = Path(repo)
    matched = _profile_from_names(_git_profile_names(repo), matchers, sections)
    if matched:
        return matched
    names = [repo.name.lower()]
    parent_name = repo.parent.name.lower() if repo.parent else ''
    if parent_name:
        names.append(parent_name)
    return _profile_from_names(names, matchers, sections) or 'none'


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
        if kind != b'blob' or mode not in (b'100644', b'100755'):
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


def _unsupported_in_diff(unsupported, rows):
    changed = [p.strip('/') for r in rows for p in (r.get('path'), r.get('old_path')) if p]
    hits = []
    for item in unsupported:
        norm = item.strip('/')
        if any(c == norm or c.startswith(norm + '/') or norm.startswith(c + '/') for c in changed):
            hits.append(item)
    return hits


CPP_STATIC_EXTS = {'.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.hh', '.hxx', '.cu', '.cuh'}
CPP_STATIC_ENGINE = 'cpp-static-review'
CPP_STATIC_BUNDLE_LIMIT = 12240
_STATIC_STATUS_RANK = {'skipped': 0, 'missing': 1, 'complete': 2, 'partial': 3, 'rejected': 4}

def _has_python_rows(rows):
    return any((r.get(key) or '').endswith('.py') for r in rows for key in ('path', 'old_path'))

def _has_cpp_prod_rows(rows):
    return any(Path(str(r.get(key))).suffix.lower() in CPP_STATIC_EXTS and not is_test(r.get(key))
               for r in rows for key in ('path', 'old_path') if r.get(key))

def _python_static_review(repo, source, out, base, head, rows, skip, unsupported):
    card = STATIC_ROOT / 'scripts/diff/mr_fact_card.py'
    if skip or not _has_python_rows(rows):
        return {'status': 'skipped', 'reason': '--skip-static or no Python changes'}
    if not STATIC_PYTHON.is_file() or not card.is_file():
        missing = [str(p) for p, ok in ((STATIC_PYTHON, STATIC_PYTHON.is_file()), (card, card.is_file())) if not ok]
        return {'status': 'rejected', 'exit_code': 2,
                'summary': 'python-static-review unavailable (missing: ' + ', '.join(missing) + '); set STATIC_REVIEW_PYTHON/STATIC_REVIEW_ROOT'}
    if unsupported:
        hit = _unsupported_in_diff(unsupported, rows)
        if hit:
            return {'status': 'rejected', 'exit_code': 2,
                    'summary': 'unsupported HEAD symlink/submodule in diff scope: ' + ', '.join(hit)}
        return {
            'status': 'skipped',
            'reason': 'baseline HEAD symlink/submodule outside diff scope; python-static-review requires regular-blob-only HEAD',
            'skipped_unsupported': list(unsupported),
        }
    facts = out / 'static-card'
    command = [STATIC_PYTHON, '-I', '-B', card, '--repo', repo,
               '--base', base, '--head', head, '--source', source,
               '--source-root', '.', '--output', facts]
    try:
        result = run(command, source.parent, timeout=300)
        rc, stdout, stderr = result.returncode, text(result.stdout), text(result.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc, stdout, stderr = 1, '', str(exc)
    log = out / (card.stem + '.log')
    log.write_text(stdout + '\n' + stderr, encoding='utf-8')
    stages = [{'entry': str(card), 'exit_code': rc, 'log': str(log)}]
    return {'status': 'complete' if rc == 0 else 'partial' if rc == 1 else 'rejected',
            'exit_code': rc, 'stages': stages, 'output_paths': [str(facts)] if facts.exists() else [],
            'summary': ('限定静态流程完整；不证明无缺陷' if rc == 0 else
                        '仅部分静态证据，禁下负面结论' if rc == 1 else '身份/契约失配，拒收')}

def _cpp_result(status, exit_code, output_paths=(), incomplete_reasons=(), coverage=None, summary=''):
    return {'engine': CPP_STATIC_ENGINE, 'status': status, 'exit_code': exit_code, 'output_paths': list(output_paths),
            'incomplete_reasons': list(incomplete_reasons), 'coverage': coverage if isinstance(coverage, dict) else {}, 'summary': str(summary or '')}

def _reasons(value):
    if isinstance(value, (list, tuple)): return [str(x) for x in value if x is not None and str(x)]
    return [str(value)] if value is not None and str(value).strip() else []

def _exit_code(value):
    if isinstance(value, bool): return None
    if isinstance(value, int): return value
    return int(value.strip()) if isinstance(value, str) and re.fullmatch(r'-?\d+', value.strip()) else None

def _md_sha(content, label):
    match = re.search(r'(?im)^\s*(?:[-*]\s*)?(?:\*\*)?' + re.escape(label) + r'(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.+?)\s*$', content)
    value = match.group(1).strip().strip('`').strip('*').strip() if match else ''; token = re.search(r'[0-9a-fA-F]{7,64}', value)
    return (token.group(0) if token else value).lower() or None

def _card_facts(content):
    status = re.search(r'(?im)^\s*-\s*Status\s*:\s*`?([A-Za-z_]+)`?', content); section = re.search(r'(?mis)^##\s*6\.\s*LSP Session\b(.*?)(?=^##\s|\Z)', content)
    lsp = re.search(r'(?im)^\s*-\s*Status\s*:\s*`?([^`\s]+)`?', section.group(1)) if section else None
    inc = [m.group(1) for line in content.splitlines() for m in [re.match(r'\s*-\s*incomplete\s*:\s*(.+?)\s*$', line, re.I)] if m]
    return (status.group(1).lower() if status else ''), (lsp.group(1).strip().lower() if lsp else None), inc

def _cpp_review(status_path, card_path, base, head, patch_bytes):
    paths = [str(x) for x in (status_path, card_path) if x is not None]
    result = lambda status, ec, inc=(), cov=None, summary='': _cpp_result(status, ec, paths, inc, cov, summary)
    if status_path is None:
        try: content = card_path.read_text(encoding='utf-8', errors='replace')
        except OSError as exc: return result('rejected', 2, summary=f'显式 cpp fact card 不可读：{exc}')
        if not content.strip(): return result('rejected', 2, summary='显式 cpp fact card 为空/不可解析')
        for label, expected, key in (('Base SHA', base, 'base'), ('Head SHA', head, 'head')):
            actual = _md_sha(content, label)
            if actual is not None and actual != str(expected).lower():
                return result('rejected', 2, summary=f'仅 MD 无 status：{label} 失配（card={actual}, {key}={expected}）')
        md_status, lsp, reasons = _card_facts(content)
        if md_status == 'rejected': return result('rejected', 2, reasons, summary='C++ fact card 状态 rejected（MD status）')
        partial = md_status in ('partial', 'error') or bool(reasons)
        if lsp is not None and lsp != 'ready':
            partial = True; reasons.append('lsp_status_not_ready') if not any('lsp' in x.lower() for x in reasons) else None
        if md_status and md_status not in ('complete', 'partial', 'error'):
            partial = True; reasons.append(f'md_status_{md_status}') if not reasons else None
        if not partial: return result('complete', 0, summary='C++ 静态流程完整；仅覆盖 changed production，不证全仓无死码/无重复')
        return result('partial', 1, reasons or ['partial_evidence'], summary='C++ 仅部分静态证据（CDB/LSP 存在盲区），不下全仓无死码/无重复结论')
    try: status = json.loads(status_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError) as exc: return result('rejected', 2, summary=f'cpp-static-status.json 坏/不可解析：{exc}')
    if not isinstance(status, dict): return result('rejected', 2, summary='cpp-static-status.json 非对象/不可解析')
    if 'local_base_sha' in status and status.get('local_base_sha') not in (None, '') and str(status.get('local_base_sha')) != base:
        return result('rejected', 2, summary=f'local_base_sha 失配（status={status.get("local_base_sha")}, base={base}）')
    if 'local_head_sha' in status:
        local_head = status.get('local_head_sha')
        if local_head is None:
            current_hash = hashlib.sha256(patch_bytes or b'').hexdigest()
            if status.get('patch_sha256') != current_hash:
                return result('rejected', 2, summary=f'local_head_sha 为 None（工作树）且 patch_sha256 与当前 diff.patch hash 不同（status={status.get("patch_sha256")}, diff={current_hash}）')
        elif str(local_head) != head: return result('rejected', 2, summary=f'local_head_sha 失配（status={local_head}, head={head}）')
    exit_code = _exit_code(status.get('exit_code')); status_value = str(status.get('status') or '').lower()
    if exit_code is None or not status_value: return result('rejected', 2, summary='cpp-static-status.json 缺有效 status/exit_code，契约不可解析')
    reasons = _reasons(status.get('incomplete_reasons')); coverage = status.get('coverage') if isinstance(status.get('coverage'), dict) else {}
    if exit_code == 2 or status_value == 'rejected':
        return result('rejected', 2, reasons, coverage, 'C++ 静态事实卡 rejected/exit 2：' + str(status.get('reason') or '身份/契约失配，拒收'))
    unknown = status.get('unknown_cdb_files'); unknown = unknown if unknown is not None else coverage.get('unknown_cdb_files')
    lsp, dup = status.get('lsp_status'), status.get('duplicates_status')
    if unknown and 'unknown_cdb_files' not in reasons: reasons.append('unknown_cdb_files')
    if lsp != 'ready' and not any('lsp' in x.lower() for x in reasons): reasons.append('lsp_status_not_ready')
    if dup == 'unknown' and not any('duplicate' in x.lower() for x in reasons): reasons.append('duplicates_status_unknown')
    partial = (exit_code == 1 or status_value in ('partial', 'error', 'skipped', 'missing') or bool(reasons) or unknown
               or lsp != 'ready' or dup == 'unknown' or (exit_code == 0 and status_value not in ('', 'complete')))
    if not partial: return result('complete', 0, (), coverage, 'C++ 静态流程完整；仅覆盖 changed production，不证全仓无死码/无重复')
    return result('partial', 1, reasons or ['incomplete_evidence'], coverage, 'C++ 仅部分静态证据（CDB/LSP 存在盲区），保留已知事实，不下全仓无死码/无重复结论')

def _find_cpp_artifacts(out, explicit):
    pick = lambda parent: next((x for x in (parent / 'cpp-fact-card.md', parent / 'core-fact/fact-card.md', parent / 'fact-card.md') if x.is_file()), None)
    if explicit is not None:
        raw = os.path.expanduser(str(explicit)); path = Path(raw)
        if not path.exists(): return None, None, f'显式 cpp-fact-card 路径不存在：{raw}'
        if path.is_dir():
            sp = path / 'cpp-static-status.json'; card = pick(path)
            if not sp.is_file() and card is None: return None, None, f'显式 cpp-fact-card 目录无可解析产物：{raw}'
            return (sp if sp.is_file() else None), card, None
        if not path.is_file(): return None, None, f'显式 cpp-fact-card 路径不可解析：{raw}'
        if path.suffix.lower() == '.json':
            sibs = [path.parent / 'cpp-fact-card.md', path.parent / 'core-fact/fact-card.md']
            if path.name == 'fact-card.json': sibs.insert(0, path.with_name('fact-card.md'))
            return path, next((x for x in sibs if x.is_file()), None), None
        if path.suffix.lower() in ('.md', '.markdown'):
            cands = [path.parent / 'cpp-static-status.json']
            if path.name == 'fact-card.md' and path.parent.name == 'core-fact': cands.append(path.parent.parent / 'cpp-static-status.json')
            return next((x for x in cands if x.is_file()), None), path, None
        return None, None, f'显式 cpp-fact-card 路径既非 MD 也非目录/JSON：{raw}'
    parent = Path(out); sp = parent / 'cpp-static-status.json'
    return (sp if sp.is_file() else None), pick(parent), None

def _cpp_review_from_artifacts(out, base, head, patch_bytes, explicit):
    status_path, card_path, error = _find_cpp_artifacts(out, explicit)
    if error: return _cpp_result('rejected', 2, summary=error)
    if status_path is None and card_path is None:
        return _cpp_result('missing', None, summary='未发现 C++ 静态产物（未验证边界，不伪覆盖）；请通过 devbox_smoke --cpp-static-out 同窗口生成，或用 prep_review_pack --cpp-fact-card 显式提供')
    return _cpp_review(status_path, card_path, base, head, patch_bytes)

BYTELINTER_FACTS_NAME = 'bytelinter-facts.json'
BYTELINTER_SCOPE_PREFIX = 'vendor/org-a_torch/csrc/inference/'
BYTELINTER_EXTS = {'.c', '.C', '.cc', '.cp', '.cpp', '.CPP', '.cxx', '.c++', '.h', '.H', '.hh', '.hp', '.hpp', '.HPP', '.hxx', '.h++'}
BYTELINTER_STATUSES = ('complete', 'partial', 'missing', 'parse_error', 'timeout')
BYTELINTER_RENDER_LIMIT = 900
BYTELINTER_BUNDLE_LIMIT = 2400

def _inference_cpp_rows(rows):
    for r in rows or []:
        for key in ('path', 'old_path'):
            p = str(r.get(key) or '')
            if p.startswith('./'): p = p[2:]
            if p.startswith(BYTELINTER_SCOPE_PREFIX) and Path(p).suffix in BYTELINTER_EXTS and not is_test(p):
                return True
    return False

def _find_bytelinter_facts(out, explicit):
    cands = []
    if explicit is not None:
        raw = os.path.expanduser(str(explicit)); path = Path(raw)
        if path.is_dir(): cands.append(path / BYTELINTER_FACTS_NAME)
        elif path.name == BYTELINTER_FACTS_NAME and path.is_file(): cands.append(path)
        elif path.is_file():
            cands.append(path.parent / BYTELINTER_FACTS_NAME)
            if path.name == 'fact-card.md' and path.parent.name == 'core-fact':
                cands.append(path.parent.parent / BYTELINTER_FACTS_NAME)
    cands.append(Path(out) / BYTELINTER_FACTS_NAME)
    for cand in cands:
        if cand.is_file(): return cand
    return None

def _bytelinter_line(summary, pointer):
    status = str(summary.get('status') or 'missing')
    reason = str(summary.get('reason') or 'none')
    blocking, advisory = summary.get('blocking', 0), summary.get('advisory', 0)
    cov = summary.get('coverage') if isinstance(summary.get('coverage'), dict) else {}
    inc = summary.get('incomplete_reasons') or []
    cov_text = ''
    if 'targets_total' in cov or 'targets_scanned' in cov:
        cov_text += f" coverage={cov.get('targets_scanned', 0)}/{cov.get('targets_total', 0)}"
    if 'changed_files' in cov: cov_text += f" changed={cov.get('changed_files', 0)}"
    if cov.get('uncovered_files'): cov_text += f" uncovered={cov.get('uncovered_files')}"
    if cov.get('tu_cap_hit'): cov_text += f" tu_cap={cov.get('tu_cap', 8)}(candidates={cov.get('tu_candidates', 0)})"
    inc_text = f" reasons={','.join(str(x) for x in inc)}" if inc else ''
    boundary = {
        'complete': '仅覆盖 MR 改动 inference C++ hunk，不证明全仓无告警。',
        'partial': '覆盖不完整，blocking/advisory 仅限已扫描 hunk，不证明其余改动无告警。',
        'missing': '未验证边界：本次 inference C++ 改动未完成 ByteLinter 扫描。',
        'parse_error': '解析失败已 fail-open，结果不可消费，不证明无告警。',
        'timeout': '超时已 fail-open，覆盖不完整，不证明无告警。',
    }.get(status, '状态未知，不证明无告警。')
    line = f"status={status} blocking={blocking} advisory={advisory} reason={reason}{cov_text}{inc_text}；{boundary}"
    return _cap_text_with_pointer(line, pointer, BYTELINTER_RENDER_LIMIT)

def _bytelinter_finish(summary, facts_path):
    pointer = f" … [截断；完整信息：{facts_path or 'bytelinter-facts.json'}]"
    summary['summary'] = _bytelinter_line(summary, pointer)
    return summary

def _bytelinter_summary(out, rows, explicit, base, head, patch_bytes):
    facts_path = _find_bytelinter_facts(out, explicit)
    if facts_path is None:
        if not _inference_cpp_rows(rows): return None
        return _bytelinter_finish({'status': 'missing', 'reason': 'bytelinter_facts_missing', 'blocking': 0, 'advisory': 0,
                                   'coverage': {}, 'incomplete_reasons': ['bytelinter_facts_missing'], 'facts_path': None,
                                   'findings_top': [], 'detail': None}, None)
    try: facts = json.loads(facts_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError): facts = None
    if not isinstance(facts, dict):
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_facts_invalid', 'blocking': 0, 'advisory': 0,
                                   'coverage': {}, 'incomplete_reasons': ['bytelinter_facts_invalid'], 'facts_path': str(facts_path),
                                   'findings_top': [], 'detail': None}, facts_path)
    status = facts.get('status') if isinstance(facts.get('status'), str) else ''
    b, a = facts.get('blocking'), facts.get('advisory')
    counts_ok = (isinstance(b, int) and not isinstance(b, bool) and b >= 0 and
                 isinstance(a, int) and not isinstance(a, bool) and a >= 0)
    base_ok = not ('base_sha' in facts and facts.get('base_sha') not in (None, '') and str(facts.get('base_sha')) != str(base))
    patch_hash = hashlib.sha256(patch_bytes or b'').hexdigest()
    local_head = facts.get('local_head_sha')
    head_ok = True
    if 'local_head_sha' in facts:
        if local_head in (None, ''):
            if facts.get('patch_sha256') not in (None, '') and str(facts.get('patch_sha256')) != patch_hash:
                head_ok = False
        elif str(local_head) != str(head):
            head_ok = False
    elif facts.get('patch_sha256') not in (None, '') and str(facts.get('patch_sha256')) != patch_hash:
        head_ok = False
    reason = facts.get('reason') if isinstance(facts.get('reason'), str) else None
    inc = [str(x) for x in facts.get('incomplete_reasons')] if isinstance(facts.get('incomplete_reasons'), list) else []
    coverage = facts.get('coverage') if isinstance(facts.get('coverage'), dict) else {}
    detail = str(facts.get('detail') or '')[:200] or None
    if status not in BYTELINTER_STATUSES:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_invalid_status', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': inc or ['bytelinter_invalid_status'],
                                   'facts_path': str(facts_path), 'findings_top': [], 'detail': detail}, facts_path)
    if not counts_ok:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_invalid_counts', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': inc or ['bytelinter_invalid_counts'],
                                   'facts_path': str(facts_path), 'findings_top': [], 'detail': detail}, facts_path)
    if not base_ok or not head_ok:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_identity_mismatch', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': ['bytelinter_identity_mismatch'],
                                   'facts_path': str(facts_path), 'findings_top': [], 'detail': detail}, facts_path)
    findings = facts.get('findings') if isinstance(facts.get('findings'), list) else []
    findings_top = []
    for f in findings[:5]:
        if not isinstance(f, dict): continue
        findings_top.append({'file': str(f.get('file') or ''), 'line': f.get('line'), 'rule': str(f.get('rule') or ''),
                             'level': str(f.get('level') or ''), 'message': str(f.get('message') or '')[:200]})
    if status not in ('complete', 'partial'):
        b, a, findings_top = 0, 0, []
    return _bytelinter_finish({'status': status, 'reason': reason, 'blocking': int(b), 'advisory': int(a),
                               'coverage': coverage, 'incomplete_reasons': inc, 'facts_path': str(facts_path),
                               'findings_top': findings_top, 'detail': detail}, facts_path)

def _bundle_bytelinter_section(out, summary):
    if not isinstance(summary, dict): return ''
    path = summary.get('facts_path') or ''
    lines = [f"- status={summary.get('status')} blocking={summary.get('blocking', 0)} advisory={summary.get('advisory', 0)} reason={summary.get('reason') or 'none'}"]
    if summary.get('incomplete_reasons'): lines.append('- incomplete_reasons=' + ','.join(str(x) for x in summary['incomplete_reasons']))
    cov = summary.get('coverage') if isinstance(summary.get('coverage'), dict) else {}
    if cov: lines.append('- coverage=' + json.dumps(cov, ensure_ascii=False, separators=(',', ':')))
    if summary.get('detail'): lines.append('- detail=' + str(summary['detail']))
    if path: lines.append(f'- 完整路径：{path}')
    top = summary.get('findings_top') or []
    if top:
        lines.append('- 代表 findings（最多 5 条；完整见 bytelinter-facts.json）：')
        for f in top:
            lines.append(f"  - {f.get('file')}:{f.get('line')} [{f.get('level')}] {f.get('rule')}: {f.get('message')}")
    body = '\n'.join(lines) + '\n'
    if _utf8_len(body) > BYTELINTER_BUNDLE_LIMIT:
        body = _utf8_prefix(body, BYTELINTER_BUNDLE_LIMIT) + f'\n[ByteLinter 摘要已按 {BYTELINTER_BUNDLE_LIMIT} B 预算截断；完整内容见：{path or "(unavailable)"}]\n'
    return f'### 4.3 ByteLinter 增量扫描\n{body}'

def _merge_static(py_res, cpp_res):
    worst = max((py_res.get('status') or '', cpp_res.get('status') or ''), key=lambda x: _STATIC_STATUS_RANK.get(x, 3))
    def unique(key):
        return list(dict.fromkeys(str(x) for res in (py_res, cpp_res) for x in (res.get(key) or [])))
    summary = '；'.join(f'{label}({res.get("status") or "unknown"}): {text}' for label, res in (('Python', py_res), ('C++', cpp_res))
                        for text in [str(res.get('summary') or res.get('reason') or '').strip()] if text)
    return {'engine': 'python+cpp', 'status': worst, 'exit_code': {'rejected': 2, 'partial': 1, 'complete': 0}.get(worst),
            'output_paths': unique('output_paths'), 'incomplete_reasons': unique('incomplete_reasons'),
            'coverage': cpp_res.get('coverage') if isinstance(cpp_res.get('coverage'), dict) else {},
            'summary': summary, 'engines': {'python': py_res, 'cpp': cpp_res}}

def static_review(repo, source, out, base, head, rows, skip, unsupported, patch_bytes=None, cpp_fact_card=None):
    has_python, has_cpp = _has_python_rows(rows), _has_cpp_prod_rows(rows)
    if not has_cpp: return _python_static_review(repo, source, out, base, head, rows, skip, unsupported)
    if patch_bytes is None:
        try: patch_bytes = (Path(out) / 'diff.patch').read_bytes()
        except OSError: patch_bytes = b''
    py_res = _python_static_review(repo, source, out, base, head, rows, skip, unsupported) if has_python else {'status': 'skipped', 'reason': '--skip-static or no Python changes'}
    cpp_res = (_cpp_result('skipped', None, summary='--skip-static：C++ 静态审查已跳过') if skip
               else _cpp_review_from_artifacts(out, base, head, patch_bytes, cpp_fact_card))
    return cpp_res if not has_python else _merge_static(py_res, cpp_res)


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


def _evidence_entry_line(manifest, out):
    parts = [str(p) for p in (manifest.get('bundle_parts') or [])]
    actual = '、'.join(parts) if parts else '未生成分片（见 manifest.json）'
    return (f"- 完整证据入口（同目录）：{out / 'review_bundle*.md'}（实际：{actual}）；"
            f"{out / 'diff.patch'}")


def _cpp_boundary_note(cpp_static):
    if not isinstance(cpp_static, dict): return ''
    status = str(cpp_static.get('status') or ''); summary = str(cpp_static.get('summary') or '').strip()
    if status == 'rejected': return f'C++ 静态事实卡被拒收（exit 2）：{summary}。'
    if status == 'partial':
        reasons = '、'.join(str(x) for x in (cpp_static.get('incomplete_reasons') or [])) or '未知'
        return f'C++ 静态证据为 partial：CDB/LSP 存在盲区（incomplete_reasons={reasons}），保留已知事实，不下全仓无死码/无重复结论。'
    if status == 'complete': return 'C++ 静态流程 complete：仅覆盖 changed production，不证明全仓无死码/无重复。'
    if status == 'missing': return 'C++ 生产改动缺少静态事实卡（未验证边界，不伪覆盖）；请通过 devbox_smoke --cpp-static-out 同窗口生成，或用 prep_review_pack --cpp-fact-card 显式提供。'
    if status == 'skipped': return 'C++ 静态审查已跳过（' + (summary or '--skip-static') + '）。'
    return f'C++ 静态审查状态 {status}：{summary}。'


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
    escalation = manifest.get('level_escalation') or {}
    escalation_note = ''
    if escalation.get('escalated'):
        escalation_note = (f"；--min-level {escalation.get('min_level')} 单向升档"
                           f"（自动档位 {escalation.get('auto_level')} -> {manifest['effective_level']}）")
    lines = [
        '# A0 Review Pack',
        f"本次验证范围：{manifest['mode']} BASE..HEAD；整 MR 语义基准 SHA：{manifest['base_sha']}",
        f"- BASE: {manifest['base_sha']}",
        f"- HEAD: {manifest['head_sha']}",
        f"- merge-base: {manifest['merge_base']}",
        f"- Gate: **{manifest['gate']}** — {gate_reason}",
        f"- Level: {manifest['effective_level']}（level_hint: {level_hint['level']}；advisory only{escalation_note}）",
        f"- Role: {manifest['role']}",
        _evidence_entry_line(manifest, out),
    ]
    if manifest.get('bundle_parts'):
        lines.append(f"- Review bundle: {out / 'review_bundle.md'}（{len(manifest['bundle_parts'])} 片，{manifest.get('bundle_bytes', 0):,} B；优先整读，禁无故重跑 git diff）")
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
    ast_unchanged = manifest.get('ast_unchanged_files') or []
    if ast_unchanged:
        lines.append(f"- AST 零语义改动文件（免全量重审）：{', '.join(str(p) for p in ast_unchanged)}")
    lines.append(f"- Static: {static_display}")
    bytelinter = manifest.get('bytelinter') if isinstance(manifest.get('bytelinter'), dict) else None
    if bytelinter:
        blt_text = str(bytelinter.get('summary') or _bytelinter_line(bytelinter, ''))
        lines.append(f"- ByteLinter: {blt_text}")
    lines.append('- 恢复建议：空 diff 请重新选择 BASE/HEAD；冲突请先解决并提交；static exit 2 请修复身份/契约后重采。')
    unverified = '静态拓扑不是调用绑定证明；未运行目标代码/CI，不代替 A3/A4 语义审查。'
    static_meta = manifest.get('static_review') or {}
    engines = static_meta.get('engines') if isinstance(static_meta, dict) and isinstance(static_meta.get('engines'), dict) else {}
    py_static = engines.get('python') if engines else (static_meta if isinstance(static_meta, dict) and static_meta.get('engine') != CPP_STATIC_ENGINE else None)
    cpp_static = engines.get('cpp') if engines else (static_meta if isinstance(static_meta, dict) and static_meta.get('engine') == CPP_STATIC_ENGINE else None)
    skipped_unsupported = (py_static or static_meta).get('skipped_unsupported') or []
    if skipped_unsupported:
        sample = ', '.join(skipped_unsupported[:8]); extra = f' 等共 {len(skipped_unsupported)} 项' if len(skipped_unsupported) > 8 else ''
        unverified += f'基线存在未改动 symlink/submodule（{sample}{extra}），已跳过 python-static-review，无 Python 静态事实卡。'
    cpp_note = _cpp_boundary_note(cpp_static)
    if cpp_note: unverified += ' ' + cpp_note
    if bytelinter and bytelinter.get('status') != 'complete':
        unverified += (f" ByteLinter 边界：status={bytelinter.get('status')}，blocking/advisory 仅限已扫描 hunk，"
                       f"不证明未覆盖范围无告警。")
    lines.append(f'- 未验证边界：{unverified}')
    artifacts = [str(out / n) for n in ('manifest.json', 'diff.patch', 'architecture.md', 'topology.md', 'neighborhood.md')]
    if bytelinter and bytelinter.get('facts_path'): artifacts.append(str(bytelinter['facts_path']))
    lines.append('- 完整产物：' + '；'.join(artifacts))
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


def _files_block(manifest, out, compact=False):
    rows = manifest['changed_files']
    if compact:
        files = '\n'.join(f"- {r['path']}" for r in rows)
        return (f"\n## Changed files（完整路径索引；{len(rows)} 项；状态/统计见 {out / 'manifest.json'}）\n"
                f"{files}\n")
    files = '\n'.join(f"- {r['status']} {r['path']}" for r in rows)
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


def _protocol_summary(manifest, protocol):
    if manifest['role'] == 'none':
        return ''
    info = protocol or {}
    path = info.get('path') or ''
    sha = info.get('sha256') or 'unavailable'
    return (f"\n## Protocol Sections（role={manifest['role']}；已摘要折叠；sha256={sha}）\n"
            f"[摘要截断；完整协议原文：{path}]\n")


def _profile_summary(manifest, profile):
    if manifest['role'] not in ('a4', 'single'):
        return ''
    info = profile or {}
    profile_name = info.get('profile') or 'none'
    if profile_name == 'none':
        return ''
    path = info.get('path') or ''
    sha = info.get('sha256') or 'unavailable'
    section_sha = info.get('section_sha256') or 'unavailable'
    return (f"\n## Single-repo Reality Profile（{profile_name}；已摘要折叠；sha256={sha}；"
            f"section_sha256={section_sha}）\n[摘要截断；完整原文：{path}]\n")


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
    opt_specs = []
    for title, content, artifact, limit, is_topo in sections:
        full_text, retained = _cap_section(title, content, out / artifact, limit)
        folded_text = _elastic_folded(title, out, artifact)
        if _utf8_len(folded_text) >= _utf8_len(full_text):
            opts = [{'mode': 'full', 'text': full_text, 'retained': retained,
                     'topo_full': bool(is_topo), 'fold': None}]
        else:
            opts = [{'mode': 'full', 'text': full_text, 'retained': retained,
                     'topo_full': bool(is_topo), 'fold': folded_text},
                    {'mode': 'fold', 'text': folded_text, 'retained': 0,
                     'topo_full': False, 'fold': None}]
        opt_specs.append((title, opts))
    combos = []
    if opt_specs:
        if len(opt_specs) == 1:
            for opt in opt_specs[0][1]:
                combos.append({'text': opt['text'], 'bytes': _utf8_len(opt['text']),
                               'retained': opt['retained'], 'topo_full': opt['topo_full'],
                               'opts': [opt]})
        else:
            for topo_opt in opt_specs[0][1]:
                for neighbors_opt in opt_specs[1][1]:
                    text = topo_opt['text'] + neighbors_opt['text']
                    combos.append({'text': text, 'bytes': _utf8_len(text),
                                   'retained': topo_opt['retained'] + neighbors_opt['retained'],
                                   'topo_full': bool(topo_opt['topo_full']),
                                   'opts': [topo_opt, neighbors_opt]})
        feasible = [combo for combo in combos if combo['bytes'] <= remaining]
        if feasible:
            chosen = max(feasible, key=lambda combo: (combo['retained'], 1 if combo['topo_full'] else 0))
        else:
            chosen = min(combos, key=lambda combo: (
                combo['bytes'], -combo['retained'], 0 if combo['topo_full'] else 1))
        optional_text, chosen_opts = chosen['text'], chosen['opts']
    else:
        optional_text, chosen_opts = '', []
    text = guaranteed + optional_text
    if _utf8_len(text) <= REVIEW_PACK_MAX_BYTES:
        return text
    hard_warning = ('\n> [字节上限] 已按 UTF-8 实际字节强制执行 review-pack.md <=64,000 B；'
                    '较长可压缩内联明细已按序摘要截断，必保头部与完整文件路径索引保留；'
                    '完整证据见同目录 review_bundle*.md 与 diff.patch。\n')
    parts = [
        ('core', core, None),
        ('protocol', protocol_block, _protocol_summary(manifest, protocol)),
        ('profile', profile_block, _profile_summary(manifest, profile)),
        ('arch', arch_block, _elastic_folded('[always:arch]', out, 'architecture.md') if arch else None),
        ('files', files_block, _files_block(manifest, out, compact=True)),
        ('warning', hard_warning, ''),
    ]
    for (title, _opts), opt in zip(opt_specs, chosen_opts):
        parts.append((title, opt['text'], opt.get('fold')))
    order = {name: index for index, (name, _, _) in enumerate(parts)}
    pending = [index for index, (_, current, alt) in enumerate(parts)
               if alt is not None and _utf8_len(alt) < _utf8_len(current)]
    pending.sort(key=lambda index: (-_utf8_len(parts[index][1]), order[parts[index][0]]))
    for index in pending:
        parts[index] = (parts[index][0], parts[index][2], None)
        if _utf8_len(''.join(part[1] for part in parts)) <= REVIEW_PACK_MAX_BYTES:
            return ''.join(part[1] for part in parts)
    result = ''.join(part[1] for part in parts)
    if _utf8_len(result) <= REVIEW_PACK_MAX_BYTES:
        return result
    mandatory = core + _files_block(manifest, out, compact=True)
    if _utf8_len(mandatory) <= REVIEW_PACK_MAX_BYTES:
        # 必保内容本身未超限：极端窄预算下丢弃非必保摘要节，仅保留必保头、路径索引与可容纳的字节上限提示。
        result = mandatory
        if _utf8_len(result + hard_warning) <= REVIEW_PACK_MAX_BYTES:
            result += hard_warning
        return result
    raise ValueError(
        f"review-pack 契约冲突：必保内容（BASE/HEAD/scope/level/门禁结论+完整文件路径索引）"
        f"UTF-8 字节数 {_utf8_len(mandatory)} 超过 {REVIEW_PACK_MAX_BYTES} B 上限，拒绝截断必保元信息")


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


BUNDLE_PART_LIMIT = 65536
BUNDLE_DATA_SUFFIXES = {'.json', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.csv', '.tsv', '.xml', '.lock', '.txt'}
def _bundle_split(doc, limit):
    chunks, data = [], doc.encode('utf-8')
    while len(data) > limit: cut = data.rfind(b'\n', 0, limit); cut = cut if cut > 0 else limit - 1; chunks.append(data[:cut + 1]); data = data[cut + 1:]
    return chunks + ([data] if data else [])
def _bundle_static_section(title, content, path=None, limit=CPP_STATIC_BUNDLE_LIMIT):
    raw = str(content or ''); body = _utf8_prefix(raw, limit); path_text = f'- 完整路径：{path}\n' if path else ''
    if _utf8_len(raw) > limit: body += f'\n[静态事实卡正文已按 {limit} B 预算截断；完整内容见：{path or "(unavailable)"}]\n'
    return f'### {title}\n{path_text}{body}'

def _bundle_cpp_section(out, cpp_res):
    card_path = None
    if isinstance(cpp_res, dict):
        for item in cpp_res.get('output_paths') or []:
            candidate = Path(str(item))
            if candidate.suffix.lower() in ('.md', '.markdown') and candidate.is_file(): card_path = candidate; break
    if not isinstance(cpp_res, dict):
        return _bundle_static_section('4.2 C++ 静态事实卡', '本次无 C++ 生产改动或未启用 C++ 静态事实卡。')
    status = str(cpp_res.get('status') or '')
    if status == 'missing':
        return _bundle_static_section('4.2 C++ 静态事实卡', 'C++ 生产改动缺少静态事实卡（未验证边界，不伪覆盖）。请通过 devbox_smoke --cpp-static-out 同窗口生成，或用 prep_review_pack --cpp-fact-card 显式提供。')
    if status == 'skipped':
        return _bundle_static_section('4.2 C++ 静态事实卡', 'C++ 静态审查已跳过：' + str(cpp_res.get('summary') or '--skip-static'), card_path)
    content = (card_path.read_text(encoding='utf-8', errors='replace') if card_path and card_path.is_file() else
               f"(C++ fact card unavailable; status={status}; summary={cpp_res.get('summary', '')}; output_paths={cpp_res.get('output_paths') or []})")
    prefix = {
        'partial': '> [未验证边界] C++ status=partial：CDB/LSP 存在盲区，保留已知事实，不下全仓无死码/无重复结论。incomplete_reasons=' + json.dumps(cpp_res.get('incomplete_reasons') or [], ensure_ascii=False) + '\n\n',
        'complete': '> [范围] C++ status=complete：仅覆盖 changed production，不证全仓无死码/无重复。\n\n',
        'rejected': f"> [拒收] C++ status=rejected：{cpp_res.get('summary', '')}\n\n",
    }.get(status, '')
    return _bundle_static_section('4.2 C++ 静态事实卡', prefix + content, card_path)


def build_review_bundle(source, out, rows, patch_bytes, meta):
    patch = text(patch_bytes); stats = meta.get('stats') or {}; diff_ptr = out / 'diff.patch'
    doc = [f"# Review bundle ({meta.get('base', '')[:12]}..{meta.get('head', '')[:12]})", f"- BASE..HEAD: {meta.get('base')} .. {meta.get('head')}；{stats.get('files', len(rows))} files, +{stats.get('added_lines', 0)}/-{stats.get('deleted_lines', 0)} lines", "- 本 bundle 已含改动 diff、改动符号完整函数体与 1 跳调用方位置，禁止无故重跑全量 `git diff` / `git show`；bundle 标明省略处请局部 `Read(offset, limit)` 或单文件 pathspec 核验。", '']
    commits = (meta.get('commits') or '').strip()
    if commits: doc += ['## 0. Commits (BASE..HEAD)', commits, '']
    doc.append('## 1. Diff')
    if _utf8_len(patch) <= 49152: doc.append(patch)
    else:
        budget, parts, cut_files, blocks = 120000 - 128 - 4600, [], [], []
        for block in filter(str.strip, re.split(r'(?m)^(?=diff --git )', patch)):
            m = re.search(r'^diff --git a/.*? b/(.*?)$', block, re.M); blocks.append((m.group(1) if m else '?', block))
        for name, block in sorted(blocks, key=lambda x: _bundle_prio(x[0])):
            if budget <= 0: cut_files.append(f'- [omitted] {name}'); continue
            cap = min(budget, 32768); truncated = _utf8_len(block) > cap; piece = _utf8_prefix(block, cap)
            miss = [l for l in block.splitlines() if l.startswith('@@') and l not in piece]
            if miss: piece += '\n[hunk headers]\n' + '\n'.join(miss[:40])
            if truncated: cut_files.append(f'- [truncated] {name}')
            parts.append(piece); budget -= _utf8_len(piece)
        tail = f'\n[diff 已按文件截断；完整原文：{diff_ptr}]'
        if cut_files:
            cut_txt = '\n'.join(cut_files)
            if _utf8_len(cut_txt) > 4096: cut_txt = _utf8_prefix(cut_txt, 3998) + '\n- ... (more files omitted)'
            tail += '\n' + cut_txt
        doc.append(_utf8_prefix('\n'.join(parts), max(0, 120000 - _utf8_len(tail) - 16)) + tail)
    ranges, hunks, cur, n, h, oldp, syms, missed = {}, {}, None, 0, None, None, [], []
    for line in patch.splitlines():
        if line.startswith('diff --git '): cur = None; h = None; m = re.search(r'^diff --git a/.*? b/(.*?)$', line); oldp = m.group(1) if m else None
        elif line.startswith('+++ '): cur = line[6:].strip() if line.startswith('+++ b/') else None; n = 0; h = None; (ranges.setdefault(cur, set()), hunks.setdefault(cur, [])) if cur else (missed.append(oldp) if oldp else None)
        elif cur and line.startswith('@@'): m = re.match(r'@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)', line); n = int(m.group(1)); h = [n, m.group(2).strip(), []]; hunks[cur].append(h)
        elif cur is not None and line.startswith('+') and not line.startswith('+++ '): ranges[cur].add(n); h and h[2].append(n); n += 1
        elif cur is not None and line.startswith('-') and not line.startswith('--- '): a_ = max(1, n); ranges[cur].add(a_); h and h[2].append(a_)
        elif cur is not None and line.startswith(' '): n += 1
    for path, lset in ranges.items():
        fp = source / path; suffix = Path(path).suffix.lower()
        if not lset or not fp.is_file(): (missed.append(path) if lset else None); continue
        if suffix == '.py':
            try: src_ = fp.read_text(encoding='utf-8', errors='replace'); tree = ast.parse(src_)
            except (SyntaxError, ValueError, OSError): missed.append(path); continue
            lines_ = src_.splitlines(); nodes = [x for x in ast.walk(tree) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]; cand = {}; norm = sorted({max(1, min(len(lines_), ln)) for ln in lset})
            for ln in norm:
                hits = [x for x in nodes if x.lineno <= ln <= (x.end_lineno or x.lineno)]
                if hits: x = min(hits, key=lambda z: (isinstance(z, ast.ClassDef), (z.end_lineno or z.lineno) - z.lineno, -z.lineno)); cand[(x.lineno, x.end_lineno or x.lineno)] = x.name
            unc = [ln for ln in norm if not any(s <= ln <= e for s, e in cand)]; (missed.append(f'{path}:{unc[0]}..{unc[-1]}') if unc else None); syms.extend((path, name, s, e, '\n'.join(lines_[s - 1:e]), '') for (s, e), name in sorted(cand.items()))
        elif not is_doc(path) and suffix not in BUNDLE_DATA_SUFFIXES:
            with fp.open('rb') as fh: raw = fh.read(4096)
            if b'\x00' in raw: missed.append(path); continue
            lines_ = fp.read_text(encoding='utf-8', errors='replace').splitlines()
            for hh in hunks.get(path, []):
                lns_ = [max(1, min(len(lines_), x)) for x in hh[2]] or [max(1, min(len(lines_), hh[0]))]; a, b = max(1, min(lns_) - 20), max(1, min(len(lines_), max(lns_) + 20)); m = re.search(r'(?:def|class|func|function|fn|struct)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w{3,})', hh[1]) or re.search(r'(?:[A-Za-z_]\w*::)*([A-Za-z_]\w{3,})\s*\(', hh[1]); name = m.group(1) if m else ''; tag = ' [heuristic ±20L window]' + ('' if name else ' [no symbol extracted]'); syms.append((path, name, a, b, '\n'.join(lines_[a - 1:b]), tag))
    missed += [r['path'] for r in rows if r.get('kind') == 'deleted' and all(x[0] != r['path'] for x in syms)]; hdr2 = '\n## 2. 改动符号完整函数/类体'; doc.append(hdr2); used = _utf8_len(hdr2) + 1
    ordered = sorted(syms, key=lambda s: (_bundle_prio(s[0]), s[2], s[3]))
    for idx, (path, name, a, b, code, tag) in enumerate(ordered):
        if used >= 24576:
            doc.append(f'- [符号预算耗尽；其余见 diff.patch/源文件] ' + ', '.join(dict.fromkeys(s[0] for s in ordered[idx:]))); break
        lim = min(12288, 24576 - used - 1); head = f'### {path}:{a}-{b}' + (f' `{name}`' if name else '') + tag + '\n'; full = head + '```\n' + code + '\n```\n'
        if _utf8_len(full) > lim:
            mkmax = f'\n[omitted: {path}:{b}-{b} (symbol {a}-{b}); 完整见 diff.patch/源文件]\n'; room = lim - _utf8_len(head) - 8 - _utf8_len(mkmax)
            if room < 0:
                doc.append(f'- [符号预算耗尽；其余见 diff.patch/源文件] ' + ', '.join(dict.fromkeys(s[0] for s in ordered[idx:]))); break
            body = _utf8_prefix(code, room); cut = max(a, min(b, a + body.count('\n'))); full = head + '```\n' + body + f'\n[omitted: {path}:{cut}-{b} (symbol {a}-{b}); 完整见 diff.patch/源文件]\n' + '```\n'
        doc.append(full); used += _utf8_len(full) + 1
    for p in dict.fromkeys(missed): doc.append(f'- [omitted/no enclosing symbol: {p}]')
    hdr3 = '## 3. 1 跳调用方/引用位置'; doc.append(hdr3); clines, cused, rg = [], _utf8_len(hdr3) + 1, shutil.which('rg'); seen = set(); names = [(name, path, a) for path, name, a, b, code, tag in syms if len(name) >= 4 and name not in {'main', 'run', 'init', 'get', 'set', 'test'} and name.isidentifier() and not (name.startswith('__') and name.endswith('__')) and not (name in seen or seen.add(name))]
    for name, path, dline in names:
        if cused >= 12288: break
        try: raw_lines = subprocess.run([rg, '-n', '-w', '--no-heading', name, str(source)] if rg else ['grep', '-rnw', '--binary-files=without-match', name, str(source)], capture_output=True, text=True, timeout=5).stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired): raw_lines = []
        hits = [f'{p[0][len(str(source)) + 1:] if p[0].startswith(str(source) + os.sep) else p[0]}:{p[1]}' for raw in raw_lines for p in [raw.split(':', 2)] if len(p) == 3 and p[1].isdigit() and not (p[0] == str(source / path) and int(p[1]) == dline)][:8]
        line = _utf8_prefix(f'- {name} ({path}:{dline}): ' + (', '.join(hits) or '(no refs)'), 12288 - cused)
        if line: clines.append(line); cused += _utf8_len(line) + 1
    doc.extend(clines or ['(no symbols)'])
    static_meta = meta.get('static_review') if isinstance(meta, dict) else None
    cpp_res = None
    if isinstance(static_meta, dict):
        engines = static_meta.get('engines') if isinstance(static_meta.get('engines'), dict) else None
        cpp_res = (engines.get('cpp') if isinstance(engines.get('cpp'), dict) else None) if engines is not None else (static_meta if static_meta.get('engine') == CPP_STATIC_ENGINE else None)
    py_card = out / 'static-card' / 'fact-card.md'
    py_text = py_card.read_text(encoding='utf-8', errors='replace') if py_card.is_file() else '(static fact-card.md unavailable)'
    doc.append('\n## 4. 静态事实卡'); doc.append(_bundle_static_section('4.1 Python 静态事实卡', py_text, py_card)); doc.append(_bundle_cpp_section(out, cpp_res))
    blt_meta = meta.get('bytelinter') if isinstance(meta, dict) else None
    if isinstance(blt_meta, dict): doc.append(_bundle_bytelinter_section(out, blt_meta))
    body = '\n'.join(doc).rstrip('\n') + '\n'; max_raw = 4 * (BUNDLE_PART_LIMIT - 1024) - 2048
    if _utf8_len(body) > max_raw:
        keep = _utf8_prefix(body, max_raw - 8192); body = _utf8_prefix(keep + '\n## 省略文件清单（超 256KB 硬顶）\n' + '\n'.join('- ' + r['path'] for r in rows if r['path'] not in keep) + '\n', max_raw)
    chunks = _bundle_split(body, BUNDLE_PART_LIMIT - 1024); [old.unlink() for old in out.glob('review_bundle.part*.md')]
    names_ = ['review_bundle.md'] + [f'review_bundle.part{i:02d}.md' for i in range(2, min(4, len(chunks)) + 1)]
    if len(chunks) > 1: chunks[0] = _utf8_prefix('> 分片索引：' + ' | '.join(f'{names_[i]} -> {out / names_[i]}' for i in range(len(names_))) + '\n', 1024).encode('utf-8') + chunks[0]
    for i, chunk in enumerate(chunks[:4]): (out / names_[i]).write_bytes(chunk)
    parts = [str(out / names_[i]) for i in range(len(names_))]; return {'bundle_bytes': sum(len(c) for c in chunks[:4]), 'bundle_parts': parts}


def _min_level_arg(value):
    level = str(value).strip().upper()
    if level not in ('L1', 'L2', 'L3'):
        raise argparse.ArgumentTypeError(f"invalid level {value!r}; choose L1, L2, or L3")
    return level


def _shadow_log_isolated(repo):
    if os.environ.get('ORCA_PREP_SHADOW_DISABLE', '').strip().lower() not in ('', '0', 'false', 'off'):
        return True
    if (os.environ.get('ORCA_PREP_SHADOW_LOG') or '').strip():
        return False
    if any(os.environ.get(key, '').strip().lower() not in ('', '0', 'false', 'off')
           for key in ('PYTEST_CURRENT_TEST', 'UNITTEST', 'ORCA_TEST_MODE')):
        return True
    if 'pytest' in sys.modules or 'unittest' in sys.modules:
        return True
    paths = {str(repo).replace('\\', '/')}
    try: paths.add(str(Path(repo).resolve()).replace('\\', '/'))
    except (OSError, TypeError): pass
    return any(re.match(r'^/(?:private/)?tmp/tmp[^/]+(?:/|$)', path) for path in paths)


_V2_MODULE_CACHE = {}


def _v2_enabled_scenarios():
    if 'ORCA_PREP_V2_SCENARIOS' in os.environ:
        value = (os.environ.get('ORCA_PREP_V2_SCENARIOS') or '').strip().lower()
        if value in ('', '0', 'off', 'false', 'none'):
            return set()
        if value in ('all', '*'):
            return {'*'}
        return {item.strip() for item in value.split(',') if item.strip()}
    configured = _CFG.get('v2_scenarios')
    if isinstance(configured, list):
        return {item.strip().lower() for item in configured if isinstance(item, str) and item.strip()}
    return {'ops/bridge'}


def _load_v2_module():
    script = Path(os.environ.get('ORCA_PREP_SHADOW_SCRIPT') or Path(__file__).resolve().with_name('prep_review_pack_v2_shadow.py')).expanduser()
    key = str(script)
    if key in _V2_MODULE_CACHE:
        return _V2_MODULE_CACHE[key]
    try:
        spec = importlib.util.spec_from_file_location('prep_review_pack_v2_shadow', script)
        if spec is None or spec.loader is None:
            raise ImportError(f'cannot load module spec from {script}')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _V2_MODULE_CACHE[key] = module
        return module
    except Exception as exc:
        print(f'WARNING: prep_review_pack v2 unavailable ({type(exc).__name__}: {exc}); falling back to v1 routing', file=sys.stderr)
        return None


def _detect_scenario(v2, repo, rows=None):
    if v2 is None:
        return 'unknown'
    try:
        return v2.detect_scenario(repo, rows)
    except Exception as exc:
        print(f'WARNING: v2 scenario detection failed ({type(exc).__name__}: {exc}); falling back to v1 routing', file=sys.stderr)
        return 'unknown'


def _a_line_estimate(rows, stats, args, repo, patch, gate):
    hint = level_hint(rows, stats or {}, args.mode)
    a_level = hint['level'].split()[0] if args.level == 'auto' else args.level
    if args.min_level:
        ranks = {'L0': 0, 'L1': 1, 'L2': 2, 'L3': 3}
        if a_level in ranks and ranks[args.min_level] > ranks[a_level]:
            a_level = args.min_level
    conflict = ((args.head == 'HEAD' and git(repo, 'ls-files', '-u')) or
                re.search(rb'^[+ ]\s*(?:<<<<<<<|>>>>>>>)', patch, re.M))
    if not rows:
        a_gate = 'REJECT_EMPTY'
    elif conflict:
        a_gate = 'REJECT_CONFLICT'
    elif gate == 'REJECT_STATIC_EXIT2':
        a_gate = 'REJECT_STATIC_EXIT2'
    else:
        a_gate = 'PASS'
    return a_gate, a_level


def _caller_passed_scope(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    return any(a == '--scope' or a.startswith('--scope=') for a in argv)


def _record_v2_observation(repo, base, head, args, v2, d, gate, final_level, triage, patch, argv=None):
    try:
        if _shadow_log_isolated(repo):
            return
        a_gate, a_level = _a_line_estimate(d['rows'], d['stats'], args, repo, patch, gate)
        a_cost = v2._shadow_cost(v2._SHADOW_COST_A, a_gate, a_level)
        b_cost = v2._shadow_cost(v2._SHADOW_COST_B, gate, final_level)
        record = {
            'ts': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
            'repo': str(repo), 'base': base, 'head': head, 'routing_line': 'v2', 'scenario': d['scenario'],
            'scope': args.scope, 'caller_passed_scope': _caller_passed_scope(argv),
            'net_prod': d['net_prod'], 'effective_max_net': d['effective_max_net'],
            'no_bloat_gate': bool(args.no_bloat_gate), 'a_gate': a_gate, 'a_level': a_level,
            'b_gate': gate, 'b_level': final_level, 'b_net_prod': d['net_prod'],
            'b_triage_fallback': bool(triage.get('triage_fallback')),
            'code_floor': d['floor']['level'], 'dpsk_median_level': triage.get('dpsk_median_level'),
            'min_level': d.get('min_level'),
            'triage_skipped_by_flag': bool(triage.get('triage_skipped_by_flag')),
            'skip_llm_review': bool(d['skip_llm_review']),
            'est_cost_a': round(a_cost, 4), 'est_cost_b': round(b_cost, 4), 'est_delta': round(b_cost - a_cost, 4),
        }
        log_path = Path(os.environ.get('ORCA_PREP_SHADOW_LOG') or Path.home() / '.orca' / 'state' / 'prep_v2_shadow.jsonl').expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    except Exception:
        pass


def _row_stats(rows):
    adds = sum(int(r.get('added', 0) or 0) for r in rows)
    deletes = sum(int(r.get('deleted', 0) or 0) for r in rows)
    stats = {k: sum(r.get('kind') == k for r in rows) for k in ('added', 'modified', 'renamed', 'deleted')}
    stats.update(files=len(rows), added_lines=adds, deleted_lines=deletes,
                 changed_lines=adds + deletes, net_lines=adds - deletes)
    return stats


def _run_v2_line(repo, out, base, head, args, v2, commits, argv=None):
    arch = topo = neighbors = ''
    static = {'status': 'skipped', 'reason': 'pre-entry gate rejected'}
    bundle = {}
    bytelinter = None

    def static_hook(root, base_sha, head_sha, rows):
        nonlocal arch, topo, neighbors, static, bundle, bytelinter
        out.mkdir(parents=True, exist_ok=True)
        patch = git(root, 'diff', '--no-ext-diff', '--no-textconv', '--binary', '-M',
                    '--src-prefix=a/', '--dst-prefix=b/', base_sha, head_sha, '--')
        stats = _row_stats(rows)
        with tempfile.TemporaryDirectory(prefix='review-head-', dir=out) as tmp:
            source = Path(tmp)
            unsupported = snapshot(root, head_sha, source)
            arch = architecture(source, rows)
            topo = topology(source, rows)
            neighbors = neighborhood(source, rows)
            static = static_review(root, source, out, base_sha, head_sha, rows, args.skip_static,
                                   unsupported, patch_bytes=patch, cpp_fact_card=args.cpp_fact_card)
            bytelinter = _bytelinter_summary(out, rows, args.cpp_fact_card, base_sha, head_sha, patch)
            if static.get('exit_code') != 2:
                try:
                    bundle = build_review_bundle(source, out, rows, patch, {
                        'base': base_sha, 'head': head_sha, 'stats': stats, 'commits': commits,
                        'static_review': static, 'bytelinter': bytelinter})
                except Exception:
                    bundle = {}
        if static.get('exit_code') == 2:
            return {'gate': 'REJECT_STATIC_EXIT2', 'reason': static['summary']}
        return {}

    d = v2.decide(repo, base, head, args, static_hook)
    repo, base, head, merge = d['repo'], d['base'], d['head'], d['merge']
    rows, stats, cls = d['rows'], d['stats'], d['cls']
    gate, reason, floor = d['gate'], d['reason'], d['floor']
    triage, final_level, scenario = d['triage'], d['final_level'], d['scenario']
    out.mkdir(parents=True, exist_ok=True)
    (out / 'diff.patch').write_bytes(d['patch'])
    for name, content in [('architecture.md', arch), ('topology.md', topo), ('neighborhood.md', neighbors)]:
        (out / name).write_text(content, encoding='utf-8')
    level_escalation = None
    if args.min_level:
        auto_level = floor.get('level')
        base_level = auto_level if args.level == 'auto' else args.level
        rank = v2.LEVEL_RANK
        escalated = rank.get(final_level, -1) > rank.get(base_level, -1)
        level_escalation = {
            'min_level': args.min_level, 'auto_level': auto_level, 'base_level': base_level,
            'effective_level': final_level, 'escalated': escalated,
            'reason': (f'--min-level {args.min_level} raised level {base_level} to {final_level} (one-way; never downgrades)'
                       if escalated else f'--min-level {args.min_level} <= {final_level}; no downgrade'),
        }
    level_reasons = list(floor['reasons']) + [
        f"keyword_hints={len(d['keyword_hints'])}" + (f": {d['keyword_hints']}" if d['keyword_hints'] else ''),
        f"triage={triage.get('dpsk_median_level') or ('fallback' if triage.get('triage_fallback') else 'skipped')}: {triage['dpsk_reason']}",
        *([f"min_level={d['min_level']}"] if d['min_level'] else []), f'final={final_level}']
    protocol_full = load_protocol(args.role, PROTOCOL_FILE)
    profile_full = load_reality_profile(REALITY_PROFILE_FILE, args.role, args.profile, repo)
    ast_info = _ast_drift(repo, base, head, getattr(args, 'prev_head', None))
    test_added = d.get('test_added', sum(int(r.get('added', 0) or 0) for r in cls['test_files']))
    test_deleted = d.get('test_deleted', sum(int(r.get('deleted', 0) or 0) for r in cls['test_files']))
    new_test_files = d.get('new_test_files', sum(1 for r in cls['test_files'] if r.get('kind') == 'added'))
    net_test = d.get('net_test', test_added - test_deleted)
    manifest = {
        'repo': str(repo),
        'base_sha': base, 'head_sha': head, 'merge_base': merge, 'mode': args.mode,
        'scope': args.scope,
        'gate': gate, 'gate_reason': reason,
        'effective_level': final_level,
        'role': args.role,
        'profile': profile_full.get('profile', 'none'),
        'prod_files_count': cls['prod_files_count'],
        'prod_added': cls['prod_added'],
        'prod_deleted': cls['prod_deleted'],
        'test_added': test_added, 'test_deleted': test_deleted, 'net_test': net_test,
        'new_test_files': new_test_files,
        'test_files_count': cls['test_files_count'],
        'doc_files_count': cls['doc_files_count'],
        'test_only': cls['test_only'],
        'doc_only': cls['doc_only'],
        'pure_delete': cls['pure_delete'],
        'level_hint': floor,
        'level_escalation': level_escalation,
        'stats': stats,
        'changed_files': rows,
        'static_review': static,
        'bytelinter': bytelinter,
        'bundle_bytes': bundle.get('bundle_bytes', 0),
        'bundle_parts': bundle.get('bundle_parts', []),
        'protocol': _anchors_meta(protocol_full),
        'reality_profile': _profile_meta(profile_full),
        'artifacts': {n: str(out / n) for n in ('manifest.json', 'review-pack.md', 'diff.patch',
                                             'architecture.md', 'topology.md', 'neighborhood.md') + (('review_bundle.md',) if bundle.get('bundle_parts') else ())},
        'routing_line': 'v2', 'scenario': scenario,
        'ast_unchanged_files': ast_info['ast_unchanged_files'],
        'ast_no_semantic_drift': ast_info['ast_no_semantic_drift'],
        'net_prod': d['net_prod'], 'max_net': args.max_net,
        'effective_max_net': d['effective_max_net'], 'no_bloat_gate': bool(args.no_bloat_gate),
        'final_level': final_level, 'level': final_level,
        'skip_llm_review': bool(d['skip_llm_review']), 'code_floor': floor['level'],
        'keyword_hints': d['keyword_hints'], 'keyword_hints_count': len(d['keyword_hints']),
        'dpsk_votes': triage['dpsk_votes'], 'dpsk_level': triage['dpsk_median_level'],
        'dpsk_median_level': triage['dpsk_median_level'], 'dpsk_triggers': triage['dpsk_triggers'],
        'dpsk_reason': triage['dpsk_reason'], 'diff_truncated': triage['diff_truncated'],
        'triage_context': triage['triage_context'],
        'triage_fallback': triage['triage_fallback'], 'fallback_floor': triage['fallback_floor'],
        'triage_skipped_by_flag': bool(triage.get('triage_skipped_by_flag')),
        'disagreement': d['disagreement'], 'min_level': d['min_level'],
        'seat_plan': v2.SEAT_PLAN.get(final_level, '') if final_level else '',
        'level_reasons': level_reasons,
    }
    if isinstance(bytelinter, dict) and bytelinter.get('facts_path'):
        manifest['artifacts']['bytelinter_facts'] = bytelinter['facts_path']
    pack_text = render_pack(manifest, out, arch, topo, neighbors, protocol_full, profile_full)
    (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (out / 'review-pack.md').write_text(pack_text, encoding='utf-8')
    print(json.dumps(manifest, ensure_ascii=False) if args.json else f'{gate}: {out / "review-pack.md"}')
    _record_v2_observation(repo, base, head, args, v2, d, gate, final_level, triage, d['patch'], argv)
    return 0 if gate == 'PASS' else 2


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path)
    parser.add_argument('--base')
    parser.add_argument('--head', default='HEAD')
    parser.add_argument('--prev-head', default=None,
                        help='Previous reviewed HEAD SHA for AST semantic-drift comparison (preferred over base..head)')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--mode', choices=['full', 'incremental'], default='full')
    parser.add_argument('--skip-static', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--level', choices=['auto', 'L0', 'L1', 'L2', 'L3'], default='auto')
    parser.add_argument('--no-llm-triage', action='store_true')
    parser.add_argument('--triage-timeout', type=float, default=60.0)
    parser.add_argument('--triage-model', default=None)
    parser.add_argument('--min-level', type=_min_level_arg, default=None,
                        help='One-way floor (L1/L2/L3): effective level = max(auto level, min-level); never downgrades')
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
    parser.add_argument('--cpp-fact-card', type=Path, default=None,
                        help='Optional C++ static review fact card (Markdown file or artifact directory)')
    args = parser.parse_args(argv)
    if args.profile not in ('auto', 'none') and args.profile not in PROFILE_SECTIONS:
        available = ', '.join(sorted(PROFILE_SECTIONS)) or '(none configured)'
        parser.error(
            f"invalid --profile {args.profile!r}; choose auto, none, or one of: {available}; "
            "configure profile_sections in local-profile.json"
        )
    global REPOMAP, STATIC_PYTHON, STATIC_ROOT, PROTOCOL_FILE, REALITY_PROFILE_FILE
    for flag, value in (('--repo', args.repo), ('--out', args.out)):
        problem = _tmp_path_error(flag, value)
        if problem:
            print(f'ERROR: {problem}', file=sys.stderr)
            return 2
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
        if args.out is None:
            parser.error('--out is required for --render-role-only')
        render_role_copy(args.out, args.role)
        return 0
    if args.repo is None or not args.base:
        parser.error('--repo and --base are required')
    repo = args.repo.expanduser().resolve()
    try:
        root = Path(text(git(repo, 'rev-parse', '--show-toplevel')).strip()).resolve()
        explicit_out = args.out.expanduser().resolve() if args.out is not None else None
        if explicit_out is not None and (explicit_out == root or root in explicit_out.parents):
            raise ValueError('--out must be outside the repository (read-only workspace)')
        repo = root
        base = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.base + '^{commit}')).strip()
        head = text(git(repo, 'rev-parse', '--verify', '--end-of-options', args.head + '^{commit}')).strip()
        merge = text(git(repo, 'merge-base', base, head)).strip()
        out = explicit_out if explicit_out is not None else Path(_default_artifact_out(repo, base, head)).resolve()
        if out == root or root in out.parents:
            raise ValueError('--out must be outside the repository (read-only workspace)')
        commits = ''
        try:
            _more = '\n- ... (more commits omitted)'
            _cl = text(git(repo, 'log', '--no-decorate', '--format=- %h %s', f'{base}..{head}')).strip().splitlines()
            commits = '\n'.join(_cl[:20]); more_c = len(_cl) > 20
            if _utf8_len(commits) > 2048 - _utf8_len(_more): commits = _utf8_prefix(commits, 2048 - _utf8_len(_more)); more_c = True
            if more_c: commits += _more
        except Exception: commits = ''
        rows, stats = changed_files(repo, base, head)
        v2 = _load_v2_module()
        scenario = _detect_scenario(v2, repo, rows)
        enabled = _v2_enabled_scenarios()
        if v2 is not None and (scenario in enabled or '*' in enabled):
            return _run_v2_line(repo, out, base, head, args, v2, commits, argv)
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
        bundle = {}
        bytelinter = None
        if gate == 'PASS':
            with tempfile.TemporaryDirectory(prefix='review-head-', dir=out) as tmp:
                source = Path(tmp)
                unsupported = snapshot(repo, head, source)
                arch, topo, neighbors = architecture(source, rows), topology(source, rows), neighborhood(source, rows)
                static = static_review(repo, source, out, base, head, rows, args.skip_static,
                                       unsupported, patch_bytes=patch, cpp_fact_card=args.cpp_fact_card)
                bytelinter = _bytelinter_summary(out, rows, args.cpp_fact_card, base, head, patch)
                if static.get('exit_code') != 2:
                    try: bundle = build_review_bundle(source, out, rows, patch, {
                        'base': base, 'head': head, 'stats': stats, 'commits': commits,
                        'static_review': static, 'bytelinter': bytelinter})
                    except Exception: bundle = {}
            if static.get('exit_code') == 2:
                gate, reason = 'REJECT_STATIC_EXIT2', static['summary']
        for name, content in [('architecture.md', arch), ('topology.md', topo), ('neighborhood.md', neighbors)]:
            (out / name).write_text(content, encoding='utf-8')
        cls = classify_rows(rows)
        hint = level_hint(rows, stats, args.mode)
        hint_level = hint['level'].split()[0]
        base_level = hint_level if args.level == 'auto' else args.level
        effective_level = base_level
        level_escalation = None
        if args.min_level:
            ranks = {'L0': 0, 'L1': 1, 'L2': 2, 'L3': 3}
            escalated = ranks[args.min_level] > ranks[effective_level]
            if escalated:
                effective_level = args.min_level
            level_escalation = {
                'min_level': args.min_level,
                'auto_level': hint_level,
                'base_level': base_level,
                'effective_level': effective_level,
                'escalated': escalated,
                'reason': (f'--min-level {args.min_level} raised auto level {hint_level} to {effective_level} (one-way; never downgrades)'
                           if escalated else f'--min-level {args.min_level} <= {effective_level}; no downgrade'),
            }
        protocol_full = load_protocol(args.role, PROTOCOL_FILE)
        profile_full = load_reality_profile(REALITY_PROFILE_FILE, args.role, args.profile, repo)
        ast_info = _ast_drift(repo, base, head, args.prev_head)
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
            'level_escalation': level_escalation,
            'stats': stats,
            'changed_files': rows,
            'static_review': static,
            'bytelinter': bytelinter,
            'bundle_bytes': bundle.get('bundle_bytes', 0),
            'bundle_parts': bundle.get('bundle_parts', []),
            'protocol': _anchors_meta(protocol_full),
            'reality_profile': _profile_meta(profile_full),
            'artifacts': {n: str(out / n) for n in ('manifest.json', 'review-pack.md', 'diff.patch',
                                                 'architecture.md', 'topology.md', 'neighborhood.md') + (('review_bundle.md',) if bundle.get('bundle_parts') else ())},
            'routing_line': 'v1',
            'scenario': scenario,
            'ast_unchanged_files': ast_info['ast_unchanged_files'],
            'ast_no_semantic_drift': ast_info['ast_no_semantic_drift'],
        }
        if isinstance(bytelinter, dict) and bytelinter.get('facts_path'):
            manifest['artifacts']['bytelinter_facts'] = bytelinter['facts_path']
        pack_text = render_pack(manifest, out, arch, topo, neighbors, protocol_full, profile_full)
        (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (out / 'review-pack.md').write_text(pack_text, encoding='utf-8')
        print(json.dumps(manifest, ensure_ascii=False) if args.json else f'{gate}: {out / "review-pack.md"}')
        try:
            if not _shadow_log_isolated(repo):
                passed_scope = _caller_passed_scope(argv)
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
