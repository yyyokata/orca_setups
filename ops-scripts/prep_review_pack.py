#!/usr/bin/env python3
"""A0 review pack (Item 610): in-process prepare_review_pack() -> PrepResult, thin CLI, only review_bundle.md on disk.
Zero JSON state artifacts, zero shadow/v1 dual tracks, zero JSONL. Gate priority:
REJECT_CONFLICT -> REJECT_MISSING_SCOPE -> EMPTY -> REJECT_BLOAT -> REJECT_STATIC_EXIT2."""
import argparse, ast, codecs, hashlib, json, os, re, shutil, subprocess, sys, tempfile, urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from pathlib import Path
try:
    from common import protocols
except Exception:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent)); from common import protocols

_HERE = Path(__file__).resolve().parent
def _load_profile():
    raw = os.environ.get('ORCA_LOCAL_PROFILE')
    if raw and str(raw).strip(): path = Path(os.path.expanduser(str(raw).strip()))
    else:
        sibling = _HERE / 'local-profile.json'
        path = sibling if sibling.is_file() else Path.home() / '.orca' / 'local-profile.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError): return {}
_PROFILE = _load_profile()
def _cfg_section(profile):
    sec = profile.get('prep_review_pack') if isinstance(profile, dict) else None
    if not isinstance(sec, dict) and isinstance(profile, dict) and isinstance(profile.get('review_pack'), dict): sec = profile.get('review_pack')
    return sec if isinstance(sec, dict) else {}
_CFG = _cfg_section(_PROFILE)
def _cfg_path(*keys):
    for key in keys:
        value = _CFG.get(key)
        if value: return Path(os.path.expanduser(str(value)))
    return None
def _env_path(env_name, default):
    raw = os.environ.get(env_name)
    return Path(os.path.expanduser(str(raw).strip())) if raw and str(raw).strip() else Path(os.path.expanduser(str(default)))
DEFAULT_PROFILE_FILES = {
    'torch': ('serving-common.md', 'torch.md'),
    'erdos': ('serving-common.md', 'erdos.md'),
    'project-a': ('project-a.md',),
    'skills': ('skills.md',),
    'ops/bridge': ('ops.md',),
    'ops': ('ops.md',),
    'bridge': ('ops.md',),
}
DEFAULT_PROFILE_MATCHERS = ({'profile': 'skills', 'substrings': ['shared-skills', 'serving-common-skills'], 'tokens': []},
    {'profile': 'project-a', 'substrings': [], 'tokens': ['project-a']}, {'profile': 'torch', 'substrings': [], 'tokens': ['torch', 'project-b']},
    {'profile': 'erdos', 'substrings': ['org-a-erdos'], 'tokens': ['erdos']},
    {'profile': 'ops/bridge', 'substrings': ['orca_setups', 'orca-setups', 'chat-bridge', 'ops-bridge', 'shared-rules'], 'tokens': []})
def _sanitize_profile_matchers(raw):
    out = []
    for item in raw if isinstance(raw, (list, tuple)) else ():
        if not isinstance(item, dict) or not isinstance(item.get('profile'), str) or not item['profile']: continue
        subs = [str(v).lower() for v in (item.get('substrings') or []) if isinstance(v, str) and v] if isinstance(item.get('substrings'), (list, tuple)) else []
        toks = [str(v).lower() for v in (item.get('tokens') or []) if isinstance(v, str) and v] if isinstance(item.get('tokens'), (list, tuple)) else []
        if subs or toks: out.append({'profile': item['profile'], 'substrings': subs, 'tokens': toks})
    return out
PROFILE_FILES = dict(DEFAULT_PROFILE_FILES)
PROFILE_MATCHERS = _sanitize_profile_matchers(_CFG.get('profile_matchers')) + _sanitize_profile_matchers(DEFAULT_PROFILE_MATCHERS)
def _default_static_root():
    cands = [Path.home() / 'Workspace' / '.agents' / 'skills' / 'python-static-review', Path.home() / '.agents' / 'skills' / 'python-static-review']
    linked = Path.home() / '.orca' / 'bot-linked-skills'
    if linked.is_dir():
        try: cands += sorted(linked.glob('*/skills/python-static-review'))
        except OSError: pass
    for cand in cands:
        if (cand / 'scripts' / 'diff' / 'mr_fact_card.py').is_file(): return cand
    return cands[0]
def _default_static_python():
    cand = Path.home() / '.orca' / 'venvs' / 'static-review-env' / 'bin' / 'python'
    return cand if cand.is_file() else Path(sys.executable or '/usr/bin/python3')
REPOMAP = _env_path('ORCA_REPOMAP', _CFG.get('repomap') or (_HERE / 'repomap.py'))
STATIC_PYTHON = _env_path('STATIC_REVIEW_PYTHON', _CFG.get('static_python') or _default_static_python())
STATIC_ROOT = _env_path('STATIC_REVIEW_ROOT', _CFG.get('static_root') or _default_static_root())
PRINCIPLES_FILE = _env_path('ORCA_ENGINEERING_PRINCIPLES', _cfg_path('principles_file', 'engineering_principles') or (_HERE / 'engineering-principles.md'))
CHARTER_FILE = _env_path('ORCA_REVIEW_CHARTER', _cfg_path('charter_file', 'review_charter') or (_HERE / 'review-charter.md'))
PROFILES_DIR = _env_path('ORCA_PROFILES_DIR', _cfg_path('profiles_dir', 'profiles') or (_HERE / 'profiles'))

PACK_LIMIT = 32 * 1024; ARCH_RENDER_LIMIT = 4200; STATIC_RENDER_LIMIT = 1800; TOPO_RENDER_LIMIT = 2000; NEIGHBORS_RENDER_LIMIT = 1000
TRIAGE_DIFF_LIMIT = 24000; TRIAGE_FILE_SUMMARY_LIMIT = 100; TRIAGE_MAX_TOKENS = 4096
BLOAT_THRESHOLDS = {'small': 250, 'medium': 800, 'large': 2000}; SCENARIO_BLOAT_THRESHOLDS = {'ops/bridge': {'medium': 350}}
DOC_SUFFIXES = {'.md', '.markdown', '.rst', '.adoc', '.org', '.pdf'}
DOC_TXT_NAMES = {'README.TXT', 'LICENSE.TXT', 'CHANGELOG.TXT', 'NOTICE.TXT', 'AUTHORS.TXT', 'CONTRIBUTING.TXT'}
DOC_DIR_RE = re.compile(r'(^|/)docs?/', re.I); PROD_TXT_RE = re.compile(r'(^|/)(?:cmakelists|requirements[^/]*|constraints[^/]*)\.txt$', re.I)
DOC_STEMS = {'README', 'CHANGELOG', 'LICENSE', 'NOTICE', 'AUTHORS', 'CONTRIBUTING', 'HISTORY'}
TEST_DIR_RE = re.compile(r'(^|/)(?:tests?|__tests__|environment/tests|env-tests|testdata|fixtures)(/|$)')
TEST_FILE_RES = (re.compile(r'(^|/)test_[^/]+$', re.I), re.compile(r'_tests?\.[^/.]+$', re.I), re.compile(r'(^|/)conftest\.py$', re.I), re.compile(r'(^|/)tools/replay_[^/]+\.py$', re.I))
AUDIT_PUBLIC_SAFETY_RE = re.compile(r'audit[-_]public[-_]safety', re.I); NORM_DOC_RE = re.compile(r'(^|/)(?:(?:AGENTS|SKILL|CLAUDE)\.md|shared-rules/)', re.I)
KEYWORD_RE = re.compile(r'(?:pthread_mutex|std::mutex|lock_guard|unique_lock|cudaStream|cudaEvent|cudaGraph|cuStream|threading\.|asyncio\.|Lock\(|RLock\(|multiprocessing|SharedMemory|atomic<|memory_order|volatile|fork\(|signal\(|SIGTERM|SIGKILL|os\.kill|shutil\.rmtree|os\.remove|open\(.*[\'"]w)')
COMMENT_PREFIXES = ('//', '#', '/*', '*', '--')
LEVEL_ORDER = ('no_code_diff', 'L0', 'L1', 'L2', 'L3'); LEVEL_RANK = {level: rank for rank, level in enumerate(LEVEL_ORDER)}
SCENARIO_DESCRIPTIONS = {'torch': 'torch/project-b 线上推理 C++/CUDA 仓库（高并发/CUDA 生命周期敏感）', 'project-a': 'project-a 调优编排仓库', 'skills': 'shared-skills 技能文档/脚本仓库', 'ops/bridge': '本地环境/运维/hook/巡检/审查脚本仓库（指标监控为刚需，聊天桥接守轻量边界）', 'erdos': 'org-a/erdos Pilot 推理服务仓库（单进程多卡/MPS 并行）', 'unknown': '未识别仓库场景'}
OPS_BRIDGE_IDS = {'orca_setups', 'shared-rules', 'chat-bridge', 'chat_bridge', 'item244', 'item247', 'ops-scripts', 'ops_scripts'}
SCENARIO_RULES = (('skills', {'shared-skills', 'serving-common-skills', 'skills'}), ('torch', {'torch', 'project-b'}), ('project-a', {'project-a'}), ('erdos', {'erdos'}), ('ops/bridge', OPS_BRIDGE_IDS))
BUSINESS_PATH_RULES = tuple((scenario, words - {'skills'}) for scenario, words in SCENARIO_RULES[:-1])
ROW_SCENARIO_RULES = (('torch', re.compile(r'(?:^|/)csrc/inference/')), ('skills', re.compile(r'SKILL\.md(?:$|/)')),
    ('erdos', re.compile(r'(?:^|/)pilot_gpu(?:/|$)')),
    ('ops/bridge', re.compile(r'(?:^|/)(?:hooks|ops-scripts|shared-rules)/|(?:^|/)(?:prep_review_pack|review_launch|ci_watch|mr_ledger|improvement_ledger)[^/]*\.py$|(?:^|/)cron_[^/]+\.py$')))
OPS_STAGE_DIR_RE = re.compile(r'^(?:item\d+(?:-[a-z0-9_]+)*-(?:stage|staging|review-wt)|stage-item\d+(?:-[a-z0-9_]+)*)$')
CPP_STATIC_EXTS = {'.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.hh', '.hxx', '.cu', '.cuh'}; CPP_STATIC_ENGINE = 'cpp-static-review'
BYTELINTER_FACTS_NAME = 'bytelinter-facts.json'; BYTELINTER_SCOPE_PREFIX = 'vendor/org-a_torch/csrc/inference/'
BYTELINTER_STATUSES = ('complete', 'partial', 'missing', 'parse_error', 'timeout')
BYTELINTER_RENDER_LIMIT = 900; BYTELINTER_BUNDLE_LIMIT = 2400
BYTELINTER_BOUNDARIES = {
    'complete': '仅覆盖 MR 改动 inference C++ hunk，不证明全仓无告警。',
    'partial': '覆盖不完整，blocking/advisory 仅限已扫描 hunk，不证明其余改动无告警。',
    'missing': '未验证边界：本次 inference C++ 改动未完成 ByteLinter 扫描。',
    'parse_error': '解析失败已 fail-open，结果不可消费，不证明无告警。',
    'timeout': '超时已 fail-open，覆盖不完整，不证明无告警。',
}
BYTELINTER_UNKNOWN_BOUNDARY = '状态未知，不证明无告警。'

def _safe_slug_part(value, fallback='x'):
    cleaned = re.sub(r'[^A-Za-z0-9_.-]+', '-', str(value or '')).strip('-')
    return cleaned[:48] or fallback
def _default_artifact_out(repo_root, base_sha, head_sha):
    root = Path(os.path.expanduser(os.environ.get('ORCA_REVIEW_ARTIFACTS') or '~/.orca/review-artifacts'))
    return str(root / f'{_safe_slug_part(Path(repo_root).name)}-{str(base_sha)[:12]}-{str(head_sha)[:12]}')
def run(cmd, cwd=None, timeout=30):
    return subprocess.run([str(x) for x in cmd], cwd=str(cwd) if cwd else None, capture_output=True, timeout=timeout)
def git(repo, *args):
    result = subprocess.run(['git', '--no-pager', '-C', str(repo), *args], capture_output=True, timeout=60)
    if result.returncode: raise ValueError(result.stderr.decode('utf-8', 'replace').strip() or f'git failed rc={result.returncode}: {args[:2]}')
    return result.stdout
def text(data):
    return data.decode('utf-8', 'replace') if isinstance(data, (bytes, bytearray)) else str(data or '')
def is_doc(path):
    norm = str(path or '').replace('\\', '/'); name = norm.rsplit('/', 1)[-1]
    if PROD_TXT_RE.search(norm): return False
    suffix = Path(name).suffix.lower()
    if suffix in DOC_SUFFIXES: return True
    if suffix == '.txt': return bool(DOC_DIR_RE.search(norm)) or name.upper() in DOC_TXT_NAMES
    return suffix == '' and name.upper() in DOC_STEMS
def is_test(path):
    p = str(path or '').replace('\\', '/')
    if PROD_TXT_RE.search(p): return False
    return bool(p) and bool(TEST_DIR_RE.search(p) or any(rx.search(p) for rx in TEST_FILE_RES))
def _is_prod_path(path): return bool(path) and not is_doc(path) and not is_test(path)
def classify_row(row):
    paths = [row.get('path'), row.get('old_path')]
    if any(is_test(p) for p in paths if p): return 'test'
    if any(is_doc(p) for p in paths if p): return 'doc'
    return 'prod'
def classify_rows(rows):
    prod_files, test_files, doc_files = [], [], []
    for row in rows or []:
        kind = classify_row(row); (prod_files if kind == 'prod' else test_files if kind == 'test' else doc_files).append(row)
    total = lambda items, key: sum(int(r.get(key, 0) or 0) for r in items)
    prod_added, prod_deleted = total(prod_files, 'added'), total(prod_files, 'deleted')
    test_added, test_deleted = total(test_files, 'added'), total(test_files, 'deleted')
    pure_delete = bool(prod_files) and all((int(r.get('added', 0) or 0) == 0 and (int(r.get('deleted', 0) or 0) > 0 or r.get('kind') == 'deleted')) for r in prod_files if not r.get('binary'))
    return {'prod_files': prod_files, 'test_files': test_files, 'doc_files': doc_files, 'prod_files_count': len(prod_files),
        'test_files_count': len(test_files), 'doc_files_count': len(doc_files), 'prod_added': prod_added, 'prod_deleted': prod_deleted,
        'test_added': test_added, 'test_deleted': test_deleted, 'net_prod': prod_added - prod_deleted,
        'test_only': bool(rows) and not prod_files and not doc_files,
        'doc_only': bool(rows) and not prod_files and not test_files, 'pure_delete': pure_delete}
def _is_structural_change(row):
    path = str(row.get('path') or '').lower()
    return bool(row.get('old_path') or row.get('kind') in ('renamed', 'deleted') or row.get('binary') or '/csrc/' in '/' + path or path.endswith(tuple(CPP_STATIC_EXTS)))
def max_level(*levels):
    return max((level for level in levels if level in LEVEL_RANK), key=LEVEL_RANK.get, default=None)
def compute_code_floor(rows, stats=None):
    stats = stats or {}; cls = classify_rows(rows)
    added = stats.get('added_lines'); added = sum(int(r.get('added', 0) or 0) for r in rows) if added is None else added
    deleted = stats.get('deleted_lines'); deleted = sum(int(r.get('deleted', 0) or 0) for r in rows) if deleted is None else deleted
    paths = [str(n).replace('\\', '/') for r in rows for n in (r.get('path'), r.get('old_path')) if n]
    has_audit = any(AUDIT_PUBLIC_SAFETY_RE.search(p) for p in paths); has_norm_doc = any(NORM_DOC_RE.search(p) for p in paths)
    reasons = [f'{len(rows)} files, +{added}/-{deleted} lines (net {added - deleted})', f"prod: {cls['prod_files_count']} files, prod_added={cls['prod_added']}, prod_deleted={cls['prod_deleted']}; test={cls['test_files_count']}, doc={cls['doc_files_count']}"]
    tiny = (cls['prod_files_count'] == 1 and cls['prod_added'] <= 10 and cls['prod_deleted'] <= 10 and cls['test_files_count'] == 0 and not has_norm_doc and not any(_is_structural_change(r) for r in cls['prod_files']) and not cls['pure_delete'])
    if not rows: level, note = 'no_code_diff', 'empty diff (no changed files) -> no_code_diff'
    elif has_audit: level, note = 'L2', 'audit-public-safety path -> L2'
    elif (cls['doc_only'] and not has_norm_doc) or tiny: level, note = 'L0', ('non-norm doc_only -> L0' if cls['doc_only'] else 'single prod file <= 10 prod_added -> L0')
    else: level, note = 'L1', 'default deterministic floor -> L1'
    reasons.append(note)
    return {'level': level, 'reasons': reasons, 'has_audit_public_safety': has_audit, 'has_norm_doc': has_norm_doc}

def _repo_names(repo):
    repo = Path(repo); common = None
    for extra in (('--path-format=absolute',), ()):
        try: raw = text(git(repo, 'rev-parse', *extra, '--git-common-dir')).strip()
        except Exception: continue
        if raw:
            path = Path(raw); path = path if path.is_absolute() else repo / path
            try: common = path.resolve()
            except OSError: common = path
            break
    names = [repo.name]
    if common is not None:
        main = common.parent if common.name == '.git' or common.name.endswith('.git') else common
        names = [main.name, common.name, repo.name]
    out = []
    for name in names:
        if name and name.lower() != '.git' and name.lower() not in out: out.append(name.lower())
    return out, common
def detect_scenario(repo, rows=None):
    names, common = _repo_names(repo)
    for name in names:
        tokens = {token for token in re.split(r'[^a-z0-9]+', name) if token} | {name}
        for scenario, words in SCENARIO_RULES:
            if tokens & words: return scenario
    candidates = [Path(repo)] + ([common, common.parent] if common is not None else [])
    def from_path(candidate, business=False):
        tokens = set()
        for seg in [s for s in str(candidate).replace('\\', '/').lower().split('/') if s]:
            tokens.add(seg); tokens.update(t for t in re.split(r'[^a-z0-9]+', seg) if t)
        for scenario, words in (BUSINESS_PATH_RULES if business else SCENARIO_RULES[:-1]):
            if tokens & words: return scenario
        return None
    for candidate in candidates:
        scenario = from_path(candidate, business=True)
        if scenario: return scenario
    paths = []
    for row in rows or ():
        if isinstance(row, str): paths.append(row)
        elif isinstance(row, dict): paths.extend(str(row.get(k) or '') for k in ('path', 'old_path'))
    paths = [p.replace('\\', '/') for p in paths if p]
    for scenario, pattern in ROW_SCENARIO_RULES:
        if any(pattern.search(p) for p in paths): return scenario
    for scenario, words in BUSINESS_PATH_RULES:
        if any(p.startswith(w + '/') for p in paths for w in words): return scenario
    for candidate in candidates:
        segs = [s for s in str(candidate).replace('\\', '/').lower().split('/') if s]
        for idx, seg in enumerate(segs):
            if seg == '.orca' and idx + 1 < len(segs) and segs[idx + 1] in ('bots', 'staging', 'chat-scratch'): return 'ops/bridge'
            if seg in OPS_BRIDGE_IDS or seg.startswith(('item247', 'item244')) or OPS_STAGE_DIR_RE.match(seg): return 'ops/bridge'
    return 'unknown'

def changed_files(repo, base, head):
    flags = ('--no-ext-diff', '--no-textconv')
    names = git(repo, 'diff', *flags, '--name-status', '-z', '-M', base, head, '--').split(b'\0'); rows, i = [], 0
    while i < len(names) and names[i]:
        status, old = text(names[i]), text(names[i + 1]); i += 2
        path, renamed = (text(names[i]), True) if status.startswith(('R', 'C')) else (old, False)
        if renamed: i += 1
        kind = {'A': 'added', 'D': 'deleted', 'R': 'renamed'}.get(status[0], 'modified')
        rows.append({'path': path, 'old_path': old if path != old else None, 'status': status, 'kind': kind})
    nums = git(repo, 'diff', *flags, '--numstat', '-z', '-M', base, head, '--').split(b'\0'); counts, i = {}, 0
    while i < len(nums) and nums[i]:
        a, d, path = nums[i].split(b'\t', 2); i += 1
        if not path: path = nums[i + 1]; i += 2
        counts[text(path)] = (int(a) if a != b'-' else 0, int(d) if d != b'-' else 0, a == b'-')
    raw = git(repo, 'diff', *flags, '--raw', '-z', '-M', base, head, '--').split(b'\0'); modes, i = {}, 0
    while i < len(raw) and raw[i]:
        fields = text(raw[i]).split(); i += 1
        if len(fields) < 5 or i >= len(raw): continue
        old_mode, new_mode, status = fields[0].lstrip(':'), fields[1], fields[4]; path = text(raw[i]); i += 1
        if status.startswith(('R', 'C')) and i < len(raw): path = text(raw[i]); i += 1
        modes[path] = {'old_mode': old_mode, 'new_mode': new_mode, 'mode_changed': (old_mode not in ('000000', '0') and new_mode not in ('000000', '0') and old_mode != new_mode)}
    for row in rows:
        a, d, binary = counts.get(row['path'], (0, 0, False)); mode_info = modes.get(row['path'], {})
        row.update(added=a, deleted=d, binary=binary, mode_changed=bool(mode_info.get('mode_changed')), old_mode=mode_info.get('old_mode'), new_mode=mode_info.get('new_mode'))
    adds = sum(a for a, _, _ in counts.values()); deletes = sum(d for _, d, _ in counts.values())
    stats = {k: sum(r['kind'] == k for r in rows) for k in ('added', 'modified', 'renamed', 'deleted')}
    stats.update(files=len(rows), added_lines=adds, deleted_lines=deletes, changed_lines=adds + deletes, net_lines=adds - deletes)
    return rows, stats
def _ast_drift(repo, base, head, prev_head=None):
    origin = base
    if prev_head:
        try: origin = text(git(repo, 'rev-parse', '--verify', '--end-of-options', str(prev_head) + '^{commit}')).strip() or base
        except (OSError, ValueError, subprocess.SubprocessError): origin = base
    rows, _ = changed_files(repo, origin, head); unchanged = []
    for row in rows:
        path = row.get('path') or ''
        if row.get('status') != 'M' or row.get('old_path') or not path.endswith('.py'): continue
        try:
            a = ast.parse(text(git(repo, 'show', f'{origin}:{path}')))
            b = ast.parse(text(git(repo, 'show', f'{head}:{path}')))
            if ast.dump(a, include_attributes=False) == ast.dump(b, include_attributes=False): unchanged.append(path)
        except (OSError, ValueError, SyntaxError, subprocess.SubprocessError): continue
    return {'ast_unchanged_files': unchanged, 'ast_no_semantic_drift': bool(rows) and len(unchanged) == len(rows)}
def _tmp_test_compat(path):
    if os.environ.get('ORCA_TEST_MODE') == '1': return True
    if any((os.environ.get(k) or '').strip().lower() not in ('', '0', 'false', 'off') for k in ('PYTEST_CURRENT_TEST', 'UNITTEST')): return True
    return bool(re.match(r'^/(?:private/)?tmp/tmp[A-Za-z0-9_]{8}(?:/|$)', str(path)))
def _tmp_path_error(flag, value):
    if value is None: return None
    real = os.path.realpath(os.path.abspath(str(value)))
    if (real == '/tmp' or real.startswith('/tmp/') or real == '/private/tmp' or real.startswith('/private/tmp/')) and not _tmp_test_compat(real):
        return f'{flag} 位于禁止的物理 /tmp 路径: {real}；请改用 Workspace/.tmp 或默认 ~/.orca/review-artifacts'
    return None
def snapshot(repo, head, dest):
    entries, unsupported = [], []
    for record in git(repo, 'ls-tree', '-rz', '--full-tree', head).split(b'\0'):
        if not record: continue
        meta, path = record.split(b'\t', 1); mode, kind, sha = meta.split()
        if kind != b'blob' or mode not in (b'100644', b'100755'): unsupported.append(text(path)); continue
        entries.append((mode, sha, text(path)))
    batch = subprocess.run(['git', '-C', str(repo), 'cat-file', '--batch'], input=b''.join(sha + b'\n' for _, sha, _ in entries), capture_output=True, timeout=120, check=True, cwd=str(dest))
    data, pos = batch.stdout, 0
    for mode, _, name in entries:
        end = data.index(b'\n', pos); size = int(data[pos:end].split()[-1]); pos = end + 1
        path = Path(dest) / name; path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data[pos:pos + size]); pos += size + 1; path.chmod(int(mode, 8) & 0o777)
    return unsupported
def architecture(source, rows):
    paths = {'AGENTS.md' if (source / 'AGENTS.md').is_file() else 'CLAUDE.md'}
    for row in rows:
        for name in (row.get('path'), row.get('old_path')):
            if not name: continue
            parent = Path(name).parent
            while parent != Path('.'): paths.add((parent / 'AGENTS.md').as_posix()); parent = parent.parent
    blocks = []
    for name in sorted(paths):
        path = source / name
        if path.is_file():
            lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
            blocks.append(f'### {name} ({len(lines)} lines; first <=40)\n' + '\n'.join(lines[:40]))
    return '\n\n'.join(blocks) or '(no applicable AGENTS.md / CLAUDE.md in HEAD)'
def neighborhood(source, rows):
    dirs = set()
    for row in rows:
        if row.get('kind') not in ('added', 'renamed'): continue
        parent = Path(row['path']).parent; dirs.add(parent)
        for ancestor in [parent, *parent.parents]:
            for name in ('utils', 'common'):
                if (source / ancestor / name).is_dir(): dirs.add(ancestor / name)
    blocks = []
    for directory in sorted(dirs):
        path = source / directory; files = sorted(p.name + ('/' if p.is_dir() else '') for p in path.iterdir()) if path.is_dir() else []
        blocks.append(f'{directory.as_posix()}/ ({len(files)} entries): ' + ', '.join(files[:40]) + (f' ... +{len(files) - 40}' if len(files) > 40 else ''))
    return '\n'.join(blocks) or '(not triggered: no added/renamed file)'
def topology(source, rows, repomap=None):
    repomap_path = Path(repomap) if repomap is not None else REPOMAP
    if not repomap_path.is_file(): return 'skipped: repomap.py missing'
    blocks, directories = [], sorted({Path(r['path']).parent for r in rows})
    for directory in directories[:4]:
        if not (source / directory).is_dir(): continue
        try:
            result = run([sys.executable, '-I', '-B', str(repomap_path), '--root', source / directory, '--budget-tokens', '400', '--max-files', '80'], source, timeout=15)
            output = text(result.stdout if result.returncode == 0 else result.stderr).replace(str(source), 'HEAD'); output = re.sub(r' \| elapsed=\d+ms', '', output)
            blocks.append(f'{directory.as_posix()}:\n{output}')
        except (OSError, subprocess.TimeoutExpired) as exc: blocks.append(f'{directory.as_posix()}: degraded: {type(exc).__name__}')
    if len(directories) > 4: blocks.append(f'{len(directories) - 4} directories omitted; inspect diff in bundle')
    return '\n'.join(blocks) or '(no surviving changed directory)'
def _unsupported_in_diff(unsupported, rows):
    changed = [p.strip('/') for r in rows for p in (r.get('path'), r.get('old_path')) if p]
    return [item for item in unsupported if any(c == item.strip('/') or c.startswith(item.strip('/') + '/') or item.strip('/').startswith(c + '/') for c in changed)]

# ---------- triage ----------
def _decode_diff_header(header):
    def unquote(match):
        try: return codecs.escape_decode(match.group(1).encode('utf-8'))[0].decode('utf-8', 'replace')
        except Exception: return match.group(0)
    return re.sub(r'"((?:[^"\\]|\\.)*)"', unquote, header)
def _row_header_map(rows, prod_only=False):
    headers = {}
    for row in rows:
        if prod_only and classify_row(row) != 'prod': continue
        old = str(row.get('old_path') or row.get('path') or '').replace('\\', '/'); new = str(row.get('path') or row.get('old_path') or '').replace('\\', '/')
        if old and new: headers[f'a/{old} b/{new}'] = new
    return headers
def _match_prod_path(header, headers):
    decoded = _decode_diff_header(header)
    return headers.get(decoded[11:] if decoded.startswith('diff --git ') else decoded)
def _utf8_len(value): return len(str(value).encode('utf-8'))
def _utf8_prefix(value, limit):
    data = str(value).encode('utf-8')
    return str(value) if len(data) <= limit else data[:max(0, limit)].decode('utf-8', 'ignore')
def scan_keyword_hints(patch_bytes, rows):
    headers = _row_header_map(rows, prod_only=True); current, hints = None, []
    for raw_line in patch_bytes.splitlines():
        line = text(raw_line)
        if line.startswith('diff --git '): current = _match_prod_path(line, headers); continue
        if current is None or not line.startswith(('+', '-')) or line.startswith(('+++ ', '--- ')): continue
        body = line[1:]
        if body.lstrip().startswith(COMMENT_PREFIXES): continue
        match = KEYWORD_RE.search(body)
        if match:
            hints.append(f'{current} ({line[0]}): {match.group(0)} | {body.strip()[:80]}')
            if len(hints) >= 8: break
    return hints
def _diff_sections(patch_bytes):
    sections, current = [], []
    for line in patch_bytes.splitlines(keepends=True):
        if line.startswith(b'diff --git ') and current: sections.append(b''.join(current)); current = []
        current.append(line)
    return sections + ([b''.join(current)] if current else [])
def _crop_diff_with_meta(patch_bytes, rows, limit=TRIAGE_DIFF_LIMIT):
    headers = _row_header_map(rows); by_path = {str(row.get(key) or '').replace('\\', '/'): row for row in rows for key in ('path', 'old_path') if row.get(key)}
    entries = []
    for section in _diff_sections(patch_bytes):
        path = _match_prod_path(text(section.split(b'\n', 1)[0]), headers); row = by_path.get(path) if path else None; priority = 2
        if row is not None and classify_row(row) == 'prod':
            added, deleted = int(row.get('added', 0) or 0), int(row.get('deleted', 0) or 0)
            pure_delete = added == 0 and not row.get('binary', False) and (deleted > 0 or row.get('kind') == 'deleted')
            priority = 1 if (pure_delete or (path or '').lower().endswith('.lock')) else 0
        entries.append({'priority': priority, 'section': section, 'path': path, 'take': 0})
    focus = [entry for entry in entries if entry['priority'] == 0]
    if focus and limit > 0:
        if sum(len(entry['section']) for entry in focus) <= limit:
            for entry in focus: entry['take'] = len(entry['section'])
        else:
            cap = limit // len(focus)
            for entry in focus: entry['take'] = min(len(entry['section']), cap)
    used = sum(entry['take'] for entry in entries)
    for entry in entries:
        if entry['priority'] != 0: entry['take'] = min(len(entry['section']), max(0, limit - used)); used += entry['take']
    states = {str(row.get('path') or '').replace('\\', '/'): 'omitted' for row in rows}; pieces, truncated = [], False
    for entry in entries:
        section, take = entry['section'], entry['take']; state = 'omitted'
        if take <= 0: truncated = True
        elif take >= len(section): pieces.append(section); state = 'shown'
        else: pieces.append(_utf8_prefix(text(section), take).encode('utf-8')); state, truncated = 'truncated', True
        if entry['path'] in states: states[entry['path']] = state
    if any(state != 'shown' for state in states.values()): truncated = True
    return b''.join(pieces), truncated, states
def _triage_diff(repo, base, head, rows, crop_meta=None):
    common = ('--no-ext-diff', '--no-textconv', '-M', '--src-prefix=a/', '--dst-prefix=b/', base, head, '--')
    for context in ('-W', '-U6', '-U3'):
        patch = git(repo, 'diff', context, *common); cropped, truncated, states = _crop_diff_with_meta(patch, rows)
        if crop_meta is not None: crop_meta.clear(); crop_meta.update(states)
        if not truncated: return cropped, False, context
    return cropped, True, '-U3'
def _load_claude_settings():
    try:
        data = json.loads((Path.home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError): return {}
def _triage_channel(args=None):
    settings = _load_claude_settings(); env = settings.get('env') if isinstance(settings.get('env'), dict) else {}
    pick = lambda *vals: next((str(v).strip() for v in vals if v), '')
    base_url = pick(os.environ.get('ORCA_TRIAGE_BASE_URL'), os.environ.get('ANTHROPIC_BASE_URL'), env.get('ANTHROPIC_BASE_URL'))
    token = pick(os.environ.get('ORCA_TRIAGE_API_KEY'), os.environ.get('ANTHROPIC_AUTH_TOKEN'), os.environ.get('ANTHROPIC_API_KEY'), env.get('ANTHROPIC_AUTH_TOKEN'))
    model = pick(getattr(args, 'triage_model', None) if args is not None else None, os.environ.get('ORCA_TRIAGE_MODEL'), _CFG.get('triage_model'), os.environ.get('ANTHROPIC_SMALL_FAST_MODEL'), env.get('ANTHROPIC_SMALL_FAST_MODEL'), os.environ.get('ANTHROPIC_DEFAULT_HAIKU_MODEL'), env.get('ANTHROPIC_DEFAULT_HAIKU_MODEL'), 'provider-primary/fast-model[1m]')
    return base_url, token, model
def _triage_prompt(diff_bytes, rows, truncated, scenario, keyword_hints, crop_meta=None):
    cls = classify_rows(rows)
    stats = f"prod_files={cls['prod_files_count']}, prod_added={cls['prod_added']}, prod_deleted={cls['prod_deleted']}, test_files={cls['test_files_count']}, doc_files={cls['doc_files_count']}"
    hints = '; '.join(keyword_hints) if keyword_hints else '(none)'; description = SCENARIO_DESCRIPTIONS.get(scenario, SCENARIO_DESCRIPTIONS['unknown'])
    summary_rows = rows[:TRIAGE_FILE_SUMMARY_LIMIT]
    summary_lines = [f"{r.get('status') or r.get('kind') or '?'} | {str(r.get('path') or '').replace(chr(92), '/')} | +{int(r.get('added', 0) or 0)}/-{int(r.get('deleted', 0) or 0)}" + ({'truncated': ' | [TRUNCATED]', 'omitted': ' | [OMITTED]', 'shown': ' | [SHOWN]'}.get(crop_meta.get(str(r.get('path') or '').replace(chr(92), '/')), '') if isinstance(crop_meta, dict) else '') for r in summary_rows]
    if len(rows) > len(summary_rows): summary_lines.append(f'... (+{len(rows) - len(summary_rows)} more files; total {len(rows)})')
    return ('你是代码审阅档位分诊器。只根据下面的真实 git diff 判断本次改动所需审阅档位。\n只返回严格 JSON（不要 markdown 代码块、不要额外解释）：\n'
        '{"level":"L0|L1|L2|L3","triggers":["..."],"reason":"简短原因"}\n\n'
        f'仓库场景：{scenario}（{description}）\n变更统计：{stats}\ndiff 是否截断：{str(truncated).lower()}\nkeyword_hints（仅为线索，不构成一票否决）：{hints}\n\n'
        '逐文件变更摘要（全部变更文件；[TRUNCATED]/[OMITTED] 表示 diff 片段被截断/未展示）：\n' + ('\n'.join(summary_lines) if summary_lines else '(none)') + '\n\n'
        '四档口径：L0 非规范文档/格式/单文件<=10行微调；L1 主力日常（小功能/单测/规范文档/常规运维脚本）；L2 核心重构/状态机/账本/公共契约/torch常规推理优化/本地多文件基础设施大重构；L3 仅线上高并发并发锁/CUDA异步生命周期/跨服务ABI/鉴权凭据安全（<=10-15%，排除单纯搬迁/关键词字符串）。\n\n'
        f'diff：\n{text(diff_bytes)}\n')
def _classify_triage_error(exc_or_msg):
    low = str(exc_or_msg or '').lower()
    if 'channel incomplete' in low: return 'channel_incomplete'
    if 'timeout' in low or 'timed out' in low: return 'timeout'
    if 'http ' in low or 'http error' in low: return 'http_error'
    if 'invalid triage' in low or 'json' in low or 'parse' in low: return 'parse_error'
    if 'diff' in low: return 'diff_error'
    if any(x in low for x in ('urlopen', 'network', 'connection', 'socket', 'econn')): return 'network_error'
    return 'api_error'
def _call_triage_api(base_url, token, model, prompt, timeout):
    body_in = json.dumps({'model': model, 'max_tokens': TRIAGE_MAX_TOKENS, 'messages': [{'role': 'user', 'content': prompt}]})
    request = urllib.request.Request(base_url.rstrip('/') + '/v1/messages', data=body_in.encode('utf-8'), method='POST', headers={'Content-Type': 'application/json', 'x-api-key': token, 'anthropic-version': '2023-06-01'})
    with urllib.request.urlopen(request, timeout=timeout) as response: status, body = getattr(response, 'status', 200), response.read()
    if status != 200: raise RuntimeError(f'HTTP {status}')
    return json.loads(body.decode('utf-8'))
def _extract_triage_json(payload):
    blocks = payload.get('content') if isinstance(payload, dict) else None
    if not isinstance(blocks, list): raise ValueError('missing content list')
    raw = ''.join(str(b.get('text', '')) for b in blocks if isinstance(b, dict) and b.get('type') == 'text').strip()
    if not raw: raise ValueError('no text block in response')
    lines = raw.splitlines()
    if lines and lines[0].strip().startswith('```'): lines = lines[1:]
    if lines and lines[-1].strip().startswith('```'): lines = lines[:-1]
    candidates = [raw, '\n'.join(lines).strip()]
    match = re.search(r'\{.*\}', raw, re.S)
    if match: candidates.append(match.group(0))
    data, last_error = None, None
    for candidate in candidates:
        try: data = json.loads(candidate); break
        except ValueError as exc: last_error = exc
    if data is None: raise ValueError(f'invalid triage JSON: {last_error}')
    if not isinstance(data, dict): raise ValueError('triage JSON is not an object')
    level, triggers, reason = data.get('level'), data.get('triggers'), data.get('reason')
    if level not in ('L0', 'L1', 'L2', 'L3'): raise ValueError(f'invalid triage level: {level!r}')
    if not isinstance(triggers, list) or not isinstance(reason, str): raise ValueError('triage triggers must be a list and reason a string')
    return level, [str(item) for item in triggers], reason
def _triage_once(base_url, token, model, prompt, timeout):
    try:
        payload = _call_triage_api(base_url, token, model, prompt, timeout); level, triggers, reason = _extract_triage_json(payload)
        return {'level': level, 'triggers': triggers, 'reason': reason}
    except Exception as exc:
        etype = _classify_triage_error(exc)
        return {'level': None, 'error': f'{type(exc).__name__}: {exc}', 'error_type': etype if etype in protocols.TRIAGE_ERROR_TYPES else 'api_error'}
def _fallback_floor(floor, cls, scenario, keyword_hints):
    if scenario == 'torch' and keyword_hints: return 'L3'
    return 'L1' if (floor.get('level') == 'L0' or cls.get('test_only') or cls.get('doc_only') or cls.get('pure_delete')) else 'L2'
def _skipped_triage(reason, scenario):
    return {'called': False, 'dpsk_votes': [], 'dpsk_level': None, 'dpsk_median_level': None, 'dpsk_triggers': [], 'dpsk_reason': reason, 'diff_truncated': False, 'triage_fallback': False, 'triage_skipped_by_flag': False, 'fallback_floor': None, 'triage_context': None, 'scenario': scenario, 'triage_error_types': []}
def run_dpsk_triage(repo, base, head, rows, floor, args, keyword_hints, scenario):
    cls = classify_rows(rows); result = _skipped_triage('skipped', scenario)
    if floor.get('level') == 'no_code_diff' or (cls.get('doc_only') and not floor.get('has_norm_doc')):
        result['dpsk_reason'] = f"skipped: {'no_code_diff' if floor['level'] == 'no_code_diff' else 'non-norm doc_only'}"; return result
    if getattr(args, 'no_llm_triage', False):
        result.update(triage_fallback=True, triage_skipped_by_flag=True, fallback_floor=_fallback_floor(floor, cls, scenario, keyword_hints), dpsk_reason='skipped: --no-llm-triage (fallback)'); return result
    result['called'] = True; crop_meta = {}; diff_error = None
    try: triage_diff, truncated, context = _triage_diff(repo, base, head, rows, crop_meta=crop_meta)
    except Exception as exc: triage_diff, truncated, context = b'', False, None; diff_error = f'{type(exc).__name__}: {exc}'
    result.update(diff_truncated=truncated, triage_context=context)
    try:
        if diff_error: raise ValueError(diff_error)
        base_url, token, model = _triage_channel(args)
        if not base_url or not token or not model: raise ValueError('triage channel incomplete (need base_url, token, model)')
        prompt = _triage_prompt(triage_diff, rows, truncated, scenario, keyword_hints, crop_meta); timeout = getattr(args, 'triage_timeout', 60.0)
        with ThreadPoolExecutor(max_workers=3) as pool: votes = list(pool.map(lambda _: _triage_once(base_url, token, model, prompt, timeout), range(3)))
    except Exception as exc:
        etype = _classify_triage_error(exc); etype = etype if etype in protocols.TRIAGE_ERROR_TYPES else 'api_error'
        votes = [{'level': None, 'error': f'{type(exc).__name__}: {exc}', 'error_type': etype} for _ in range(3)]
    result['dpsk_votes'] = votes; successes = [vote for vote in votes if vote.get('level')]
    types = sorted({str(v.get('error_type')) for v in votes if v.get('error_type') and str(v.get('error_type')) in protocols.TRIAGE_ERROR_TYPES})
    result['triage_error_types'] = types
    if successes:
        levels = [vote['level'] for vote in successes]; median = sorted(levels, key=lambda level: LEVEL_RANK.get(level, 0))[len(levels) // 2]
        winner = next(vote for vote in successes if vote['level'] == median); reason = winner.get('reason', '')
        if len(set(levels)) > 1: reason = f'votes={levels}; {reason}'
        result.update(dpsk_level=median, dpsk_median_level=median, dpsk_triggers=winner.get('triggers', []), dpsk_reason=reason)
    else:
        errors = list(dict.fromkeys(vote.get('error', 'unknown error') for vote in votes))
        result.update(triage_fallback=True, fallback_floor=_fallback_floor(floor, cls, scenario, keyword_hints), dpsk_reason='triage_fallback[' + ','.join(types or ['api_error']) + ']: ' + '; '.join(errors))
    return result

# ---------- static review ----------
def _has_python_rows(rows): return any((r.get(key) or '').endswith('.py') for r in rows for key in ('path', 'old_path'))
def _has_cpp_prod_rows(rows): return any(Path(str(r.get(key))).suffix.lower() in CPP_STATIC_EXTS and not is_test(r.get(key)) for r in rows for key in ('path', 'old_path') if r.get(key))
def _has_inference_cpp_rows(rows):
    for row in rows or []:
        for key in ('path', 'old_path'):
            p = str(row.get(key) or ''); p = p[2:] if p.startswith('./') else p
            if p.startswith(BYTELINTER_SCOPE_PREFIX) and Path(p).suffix in CPP_STATIC_EXTS and not is_test(p): return True
    return False
def _python_static_review(repo, source, out, base, head, rows, skip, unsupported, static_python=None, static_root=None):
    static_python_path = Path(static_python) if static_python is not None else STATIC_PYTHON
    static_root_path = Path(static_root) if static_root is not None else STATIC_ROOT
    card = static_root_path / 'scripts' / 'diff' / 'mr_fact_card.py'
    if skip or not _has_python_rows(rows): return {'engine': 'python-static-review', 'status': 'skipped', 'exit_code': None, 'reason': '--skip-static or no Python changes', 'summary': 'skipped: --skip-static or no Python changes'}
    if not static_python_path.is_file() or not card.is_file():
        missing = [str(p) for p, ok in ((static_python_path, static_python_path.is_file()), (card, card.is_file())) if not ok]
        return {'engine': 'python-static-review', 'status': 'rejected', 'exit_code': 2, 'summary': 'python-static-review unavailable (missing: ' + ', '.join(missing) + '); set STATIC_REVIEW_PYTHON/STATIC_REVIEW_ROOT'}
    hit = _unsupported_in_diff(unsupported, rows)
    if hit: return {'engine': 'python-static-review', 'status': 'rejected', 'exit_code': 2, 'summary': 'unsupported HEAD symlink/submodule in diff scope: ' + ', '.join(hit)}
    if unsupported: return {'engine': 'python-static-review', 'status': 'skipped', 'exit_code': None, 'reason': 'baseline HEAD symlink/submodule outside diff scope; python-static-review requires regular-blob-only HEAD', 'skipped_unsupported': list(unsupported), 'summary': 'skipped: unsupported baseline entries outside diff'}
    tmpdir = tempfile.mkdtemp(prefix='.static-review-', dir=str(out))
    try:
        facts = Path(tmpdir) / 'static-card'
        command = [str(static_python_path), '-I', '-B', str(card), '--repo', str(repo), '--base', base, '--head', head, '--source', str(source), '--source-root', '.', '--output', str(facts)]
        try: result = run(command, Path(source).parent, timeout=300); rc, stdout, stderr = result.returncode, text(result.stdout), text(result.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc: rc, stdout, stderr = 1, '', str(exc)
        card_file = facts / 'fact-card.md'
        card_text = card_file.read_text(encoding='utf-8', errors='replace') if card_file.is_file() else ''
        summary = '限定静态流程完整；不证明无缺陷' if rc == 0 else '仅部分静态证据，禁下负面结论' if rc == 1 else '身份/契约失配，拒收'
        return {'engine': 'python-static-review', 'status': 'complete' if rc == 0 else 'partial' if rc == 1 else 'rejected', 'exit_code': rc, 'summary': summary, 'fact_card_text': card_text, 'stages': [{'entry': str(card), 'exit_code': rc, 'stderr_tail': stderr[-400:]}]}
    finally: shutil.rmtree(tmpdir, ignore_errors=True)
def _md_sha(content, label):
    match = re.search(r'(?im)^\s*(?:[-*]\s*)?(?:\*\*)?' + re.escape(label) + r'(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.+?)\s*$', content)
    value = match.group(1).strip().strip('`').strip('*').strip() if match else ''
    token = re.search(r'[0-9a-fA-F]{7,64}', value)
    return (token.group(0) if token else value).lower() or None
def _card_facts(content):
    status = re.search(r'(?im)^\s*-\s*Status\s*[:：]\s*`?([A-Za-z_]+)`?', content)
    section = re.search(r'(?mis)^##\s*6\.\s*LSP Session\b(.*?)(?=^##\s|\Z)', content)
    lsp = re.search(r'(?im)^\s*-\s*Status\s*[:：]\s*`?([^`\s]+)`?', section.group(1)) if section else None
    inc = [m.group(1) for line in content.splitlines() for m in [re.match(r'\s*-\s*incomplete\s*:\s*(.+?)\s*$', line, re.I)] if m]
    return (status.group(1).lower() if status else ''), (lsp.group(1).strip().lower() if lsp else None), inc
def _cpp_review_from_artifacts(out, rows, base, head, patch_bytes, explicit):
    def result(status, ec, inc=(), cov=None, summary='', card_text=''):
        return {'engine': CPP_STATIC_ENGINE, 'status': status, 'exit_code': ec, 'incomplete_reasons': list(inc), 'coverage': cov if isinstance(cov, dict) else {}, 'summary': str(summary or ''), 'card_text': card_text}
    status_path, card_path = None, None
    def pick(parent):
        p = Path(parent)
        return next((x for x in (p / 'cpp-fact-card.md', p / 'core-fact' / 'fact-card.md', p / 'fact-card.md') if x.is_file()), None)
    if explicit is not None:
        raw = os.path.expanduser(str(explicit)); path = Path(raw)
        if not path.exists(): return result('rejected', 2, summary=f'显式 cpp-fact-card 路径不存在：{raw}')
        if path.is_dir():
            sp = path / 'cpp-static-status.json'; card_path = pick(path); status_path = sp if sp.is_file() else None
            if status_path is None and card_path is None: return result('rejected', 2, summary=f'显式 cpp-fact-card 目录无可解析产物：{raw}')
        elif path.is_file() and path.suffix.lower() == '.json':
            status_path = path; sibs = [path.parent / 'cpp-fact-card.md', path.parent / 'core-fact' / 'fact-card.md']
            if path.name == 'fact-card.json': sibs.insert(0, path.with_name('fact-card.md'))
            card_path = next((x for x in sibs if x.is_file()), None)
        elif path.is_file() and path.suffix.lower() in ('.md', '.markdown'):
            card_path = path; cands = [path.parent / 'cpp-static-status.json']
            if path.name == 'fact-card.md' and path.parent.name == 'core-fact': cands.append(path.parent.parent / 'cpp-static-status.json')
            status_path = next((x for x in cands if x.is_file()), None)
        else: return result('rejected', 2, summary=f'显式 cpp-fact-card 路径既非 MD 也非目录/JSON：{raw}')
    else:
        sp = Path(out) / 'cpp-static-status.json'; status_path = sp if sp.is_file() else None; card_path = pick(out)
    if status_path is None and card_path is None:
        if not _has_cpp_prod_rows(rows): return result('skipped', None, summary='no C++ production changes')
        return result('missing', None, summary='C++ 生产改动缺少静态事实卡（未验证边界，不伪覆盖）；请提供 --cpp-fact-card')
    card_text = card_path.read_text(encoding='utf-8', errors='replace') if card_path and card_path.is_file() else ''
    if status_path is None:
        if not card_text.strip(): return result('rejected', 2, summary='显式 cpp fact card 为空/不可解析')
        for label, expected in (('Base SHA', base), ('Head SHA', head)):
            actual = _md_sha(card_text, label)
            if actual is not None and actual != str(expected).lower(): return result('rejected', 2, summary=f'仅 MD 无 status：{label} 失配（card={actual}, expected={expected}）', card_text=card_text)
        md_status, lsp, reasons = _card_facts(card_text)
        if md_status == 'rejected': return result('rejected', 2, reasons, summary='C++ fact card 状态 rejected（MD status）', card_text=card_text)
        partial = md_status in ('partial', 'error') or bool(reasons)
        if lsp is not None and lsp != 'ready':
            partial = True
            if not any('lsp' in x.lower() for x in reasons): reasons.append('lsp_status_not_ready')
        if not partial: return result('complete', 0, summary='C++ 静态流程完整；仅覆盖 changed production，不证全仓无死码/无重复', card_text=card_text)
        return result('partial', 1, reasons or ['partial_evidence'], summary='C++ 仅部分静态证据，不下全仓无死码/无重复结论', card_text=card_text)
    try: status = json.loads(status_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError) as exc: return result('rejected', 2, summary=f'cpp-static-status.json 坏/不可解析：{exc}', card_text=card_text)
    if not isinstance(status, dict): return result('rejected', 2, summary='cpp-static-status.json 非对象/不可解析', card_text=card_text)
    if 'local_base_sha' in status and status.get('local_base_sha') not in (None, '') and str(status.get('local_base_sha')) != base:
        return result('rejected', 2, summary=f"local_base_sha 失配（status={status.get('local_base_sha')}, base={base}）", card_text=card_text)
    if 'local_head_sha' in status:
        local_head = status.get('local_head_sha')
        if local_head is None:
            if status.get('patch_sha256') != hashlib.sha256(patch_bytes or b'').hexdigest(): return result('rejected', 2, summary='local_head_sha 为 None 且 patch_sha256 与当前 diff hash 不同', card_text=card_text)
        elif str(local_head) != head: return result('rejected', 2, summary=f'local_head_sha 失配（status={local_head}, head={head}）', card_text=card_text)
    exit_code = status.get('exit_code')
    if isinstance(exit_code, bool): exit_code = None
    elif isinstance(exit_code, str) and re.fullmatch(r'-?\d+', exit_code.strip()): exit_code = int(exit_code.strip())
    status_value = str(status.get('status') or '').lower()
    if not isinstance(exit_code, int) or not status_value: return result('rejected', 2, summary='cpp-static-status.json 缺有效 status/exit_code，契约不可解析', card_text=card_text)
    reasons = [str(x) for x in (status.get('incomplete_reasons') or []) if str(x)]; coverage = status.get('coverage') if isinstance(status.get('coverage'), dict) else {}
    if exit_code == 2 or status_value == 'rejected': return result('rejected', 2, reasons, coverage, 'C++ 静态事实卡 rejected/exit 2：' + str(status.get('reason') or '身份/契约失配，拒收'), card_text)
    unknown = status.get('unknown_cdb_files') or coverage.get('unknown_cdb_files'); lsp, dup = status.get('lsp_status'), status.get('duplicates_status')
    if unknown and 'unknown_cdb_files' not in reasons: reasons.append('unknown_cdb_files')
    if lsp != 'ready' and not any('lsp' in x.lower() for x in reasons): reasons.append('lsp_status_not_ready')
    if dup == 'unknown' and not any('duplicate' in x.lower() for x in reasons): reasons.append('duplicates_status_unknown')
    partial = (exit_code == 1 or status_value in ('partial', 'error', 'skipped', 'missing') or bool(reasons) or unknown or lsp != 'ready' or dup == 'unknown' or (exit_code == 0 and status_value != 'complete'))
    if not partial: return result('complete', 0, (), coverage, 'C++ 静态流程完整；仅覆盖 changed production，不证全仓无死码/无重复', card_text)
    return result('partial', 1, reasons or ['incomplete_evidence'], coverage, 'C++ 仅部分静态证据（CDB/LSP 存在盲区），保留已知事实，不下全仓无死码/无重复结论', card_text)
def _bytelinter_boundary(status):
    return BYTELINTER_BOUNDARIES.get(str(status or ''), BYTELINTER_UNKNOWN_BOUNDARY)
def _bytelinter_coverage_text(coverage):
    cov = coverage if isinstance(coverage, dict) else {}
    cov_text = ''
    if 'targets_total' in cov or 'targets_scanned' in cov:
        cov_text += f" coverage={cov.get('targets_scanned', 0)}/{cov.get('targets_total', 0)}"
    if 'changed_files' in cov: cov_text += f" changed={cov.get('changed_files', 0)}"
    if cov.get('uncovered_files'): cov_text += f" uncovered={cov.get('uncovered_files')}"
    if cov.get('tu_cap_hit'): cov_text += f" tu_cap={cov.get('tu_cap', 8)}(candidates={cov.get('tu_candidates', 0)})"
    return cov_text
def _bytelinter_line(summary, pointer):
    status = str(summary.get('status') or 'missing')
    reason = str(summary.get('reason') or 'none')
    blocking, advisory = summary.get('blocking', 0), summary.get('advisory', 0)
    cov = summary.get('coverage') if isinstance(summary.get('coverage'), dict) else {}
    inc = summary.get('incomplete_reasons') or []
    cov_text = _bytelinter_coverage_text(cov)
    inc_text = f" reasons={','.join(str(x) for x in inc)}" if inc else ''
    boundary = _bytelinter_boundary(status)
    line = f"status={status} blocking={blocking} advisory={advisory} reason={reason}{cov_text}{inc_text}；{boundary}"
    if _utf8_len(line) <= BYTELINTER_RENDER_LIMIT: return line
    pointer = str(pointer); head = f"status={status} blocking={blocking} advisory={advisory} reason="; tail = f"；{boundary}"
    fixed = _utf8_len(head) + _utf8_len(tail)
    if fixed + _utf8_len(pointer) > BYTELINTER_RENDER_LIMIT:
        pointer = f" … [截断；完整信息：{BYTELINTER_FACTS_NAME}]"
    room = BYTELINTER_RENDER_LIMIT - fixed - _utf8_len(pointer)
    if room < 0: return _utf8_prefix(head + tail + pointer, BYTELINTER_RENDER_LIMIT)
    return f"{head}{_utf8_prefix(reason + cov_text + inc_text, room)}{tail}{pointer}"
def _bytelinter_finish(summary, facts_path):
    pointer = f" … [截断；完整信息：{facts_path or BYTELINTER_FACTS_NAME}]"
    summary['summary'] = _bytelinter_line(summary, pointer)
    summary['facts_path'] = str(facts_path) if facts_path else None
    return summary
def _bytelinter_findings_top(facts):
    findings = facts.get('findings') if isinstance(facts.get('findings'), list) else []
    findings_top = []
    for f in findings:
        if not isinstance(f, dict): continue
        findings_top.append({'file': str(f.get('file') or ''), 'line': f.get('line'), 'rule': str(f.get('rule') or ''),
                             'level': str(f.get('level') or ''), 'message': str(f.get('message') or '')[:200]})
        if len(findings_top) >= 5: break
    return findings_top
def _bytelinter_summary(out, rows, explicit, base, head, patch_bytes, source=None):
    cands = []
    if explicit is not None:
        raw = os.path.expanduser(str(explicit)); path = Path(raw)
        if path.is_dir(): cands.append(path / BYTELINTER_FACTS_NAME)
        elif path.name == BYTELINTER_FACTS_NAME and path.is_file(): cands.append(path)
        elif path.is_file(): cands.append(path.parent / BYTELINTER_FACTS_NAME)
    cands.append(Path(out) / BYTELINTER_FACTS_NAME)
    if source is not None: cands.append(Path(source) / BYTELINTER_FACTS_NAME)
    facts_path = next((c for c in cands if c.is_file()), None)
    if facts_path is None:
        if not _has_inference_cpp_rows(rows): return None
        return _bytelinter_finish({'status': 'missing', 'reason': 'bytelinter_facts_missing', 'blocking': 0, 'advisory': 0,
                                   'coverage': {}, 'incomplete_reasons': ['bytelinter_facts_missing'], 'findings_top': [], 'detail': None}, None)
    try: facts = json.loads(facts_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError): facts = None
    if not isinstance(facts, dict):
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_facts_invalid', 'blocking': 0, 'advisory': 0,
                                   'coverage': {}, 'incomplete_reasons': ['bytelinter_facts_invalid'], 'findings_top': [], 'detail': None}, facts_path)
    status = facts.get('status') if isinstance(facts.get('status'), str) else ''
    b, a = facts.get('blocking'), facts.get('advisory')
    counts_ok = all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (b, a))
    base_ok = not ('base_sha' in facts and facts.get('base_sha') not in (None, '') and str(facts.get('base_sha')) != str(base))
    patch_hash = hashlib.sha256(patch_bytes or b'').hexdigest(); head_ok = True
    if 'local_head_sha' in facts:
        local_head = facts.get('local_head_sha')
        if local_head in (None, ''):
            if facts.get('patch_sha256') not in (None, '') and str(facts.get('patch_sha256')) != patch_hash: head_ok = False
        elif str(local_head) != str(head): head_ok = False
    elif facts.get('patch_sha256') not in (None, '') and str(facts.get('patch_sha256')) != patch_hash: head_ok = False
    inc = [str(x) for x in facts.get('incomplete_reasons')] if isinstance(facts.get('incomplete_reasons'), list) else []
    coverage = facts.get('coverage') if isinstance(facts.get('coverage'), dict) else {}
    reason = facts.get('reason') if isinstance(facts.get('reason'), str) else None
    detail = str(facts.get('detail') or '')[:200] or None
    if status not in BYTELINTER_STATUSES:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_invalid_status', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': inc or ['bytelinter_invalid_status'],
                                   'findings_top': [], 'detail': detail}, facts_path)
    if not counts_ok:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_invalid_counts', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': inc or ['bytelinter_invalid_counts'],
                                   'findings_top': [], 'detail': detail}, facts_path)
    if not base_ok or not head_ok:
        return _bytelinter_finish({'status': 'parse_error', 'reason': 'bytelinter_identity_mismatch', 'blocking': 0, 'advisory': 0,
                                   'coverage': coverage, 'incomplete_reasons': ['bytelinter_identity_mismatch'],
                                   'findings_top': [], 'detail': detail}, facts_path)
    findings_top = _bytelinter_findings_top(facts)
    if status not in ('complete', 'partial'): b, a, findings_top = 0, 0, []
    return _bytelinter_finish({'status': status, 'reason': reason, 'blocking': int(b), 'advisory': int(a),
                               'coverage': coverage, 'incomplete_reasons': inc, 'findings_top': findings_top, 'detail': detail}, facts_path)
def _bundle_bytelinter_section(summary):
    if not isinstance(summary, dict): return ''
    status = str(summary.get('status') or 'missing'); path = summary.get('facts_path') or ''
    boundary = _bytelinter_boundary(status); reason = str(summary.get('reason') or 'none')
    cov = summary.get('coverage') if isinstance(summary.get('coverage'), dict) else {}
    inc = summary.get('incomplete_reasons') or []; top = summary.get('findings_top') or []
    title = '### 4.3 ByteLinter 事实'; cov_text = _bytelinter_coverage_text(cov).strip()
    lines = [f"- status={status} blocking={summary.get('blocking', 0)} advisory={summary.get('advisory', 0)} reason={reason}",
             f"- 边界：{boundary}"]
    if cov_text: lines.append(f"- coverage 摘要：{cov_text}")
    if inc: lines.append('- incomplete_reasons=' + ','.join(str(x) for x in inc))
    if cov: lines.append('- coverage=' + json.dumps(cov, ensure_ascii=False, separators=(',', ':')))
    if summary.get('detail'): lines.append('- detail=' + str(summary['detail']))
    if path: lines.append(f'- 完整路径：{path}')
    if top:
        lines.append('- 代表 findings（最多 5 条；完整见 bytelinter-facts.json）：')
        for f in top:
            lines.append(f"  - {f.get('file')}:{f.get('line')} [{f.get('level')}] {f.get('rule')}: {f.get('message')}")
    full = title + '\n' + '\n'.join(lines)
    if _utf8_len(full) <= BYTELINTER_BUNDLE_LIMIT: return full
    note = f"[ByteLinter 摘要已按 {BYTELINTER_BUNDLE_LIMIT} B 预算截断；完整内容见：{path or BYTELINTER_FACTS_NAME}]"
    if _utf8_len(note) > 400:
        note = f"[ByteLinter 摘要已按 {BYTELINTER_BUNDLE_LIMIT} B 预算截断；完整内容见：{BYTELINTER_FACTS_NAME}]"
    budget = BYTELINTER_BUNDLE_LIMIT - _utf8_len(note) - 1; out = [title]; used = _utf8_len(title)
    def add(text, cap=None):
        nonlocal used
        avail = budget - used - 1
        if avail <= 0: return
        raw = _utf8_prefix(text, cap) if cap is not None else str(text)
        if _utf8_len(raw) > avail: raw = _utf8_prefix(raw, avail)
        if not raw: return
        out.append(raw); used += 1 + _utf8_len(raw)
    add(f"- status={status} blocking={summary.get('blocking', 0)} advisory={summary.get('advisory', 0)} reason={reason}", 300)
    add(f"- 边界：{boundary}")
    if cov_text: add(f"- coverage 摘要：{cov_text}", 300)
    if top:
        add('- 代表 findings（最多 5 条；完整见 bytelinter-facts.json）：')
        for f in top:
            add(f"  - {f.get('file')}:{f.get('line')} [{f.get('level')}] {f.get('rule')}: {f.get('message')}")
    if inc: add('- incomplete_reasons=' + ','.join(str(x) for x in inc), 240)
    if cov: add('- coverage=' + json.dumps(cov, ensure_ascii=False, separators=(',', ':')), 240)
    if summary.get('detail'): add('- detail=' + str(summary['detail']), 200)
    if path: add(f'- 完整路径：{path}', 240)
    out.append(note)
    return '\n'.join(out)
def _merge_static(py_res, cpp_res):
    engines = {'python': py_res, 'cpp': cpp_res}; statuses = [str(r.get('status') or '') for r in (py_res, cpp_res) if isinstance(r, dict)]
    exit_code = 2 if any(s == 'rejected' for s in statuses) else 1 if any(s == 'partial' for s in statuses) else 0
    return {'status': 'rejected' if exit_code == 2 else 'partial' if exit_code == 1 else 'complete', 'exit_code': exit_code,
            'summary': '; '.join(f"{k}={v.get('status')}: {v.get('summary', '')}" for k, v in engines.items() if isinstance(v, dict)), 'engines': engines}
def static_review(repo, source, out, base, head, rows, skip, unsupported, patch_bytes=None, cpp_fact_card=None, static_python=None, static_root=None):
    return _merge_static(_python_static_review(repo, source, out, base, head, rows, skip, unsupported, static_python=static_python, static_root=static_root),
                         _cpp_review_from_artifacts(out, rows, base, head, patch_bytes or b'', cpp_fact_card))

# ---------- protocol / profile (physical full-file direct injection, zero anchors) ----------
def _read_full_doc(path, label):
    p = Path(path)
    try: raw = p.read_bytes()
    except OSError as exc: return None, f'{label} unavailable: {p} ({type(exc).__name__})'
    try: content = raw.decode('utf-8')
    except UnicodeDecodeError as exc: return None, f'{label} not valid UTF-8: {p} ({exc})'
    if not content.strip(): return None, f'{label} empty: {p}'
    return content, None

def load_protocol(role, principles_path, charter_path=None):
    principles_path = Path(principles_path)
    charter_path = Path(charter_path) if charter_path is not None else CHARTER_FILE
    info = {'role': role,
            'principles': {'path': str(principles_path), 'content': None, 'sha256': None, 'bytes': 0},
            'charter': {'path': str(charter_path), 'content': None, 'sha256': None, 'bytes': 0},
            'degraded': False, 'errors': [], 'sections': {}}
    if role == 'none': return info
    for key, path, label in (('principles', principles_path, 'engineering-principles.md'), ('charter', charter_path, 'review-charter.md')):
        content, err = _read_full_doc(path, label)
        if err:
            info['errors'].append(err); continue
        raw = content.encode('utf-8')
        info[key].update(content=content, sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        info['sections'][key] = content
    info['degraded'] = bool(info['errors'])
    return info

def _matcher_name_hit(name, matcher):
    if any(part in name for part in matcher.get('substrings') or ()): return True
    tokens = {token for token in re.split(r'[^a-z0-9]+', name) if token}
    return any(token in tokens for token in matcher.get('tokens') or ())
def _git_profile_names(repo):
    names = []
    try:
        result = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--git-common-dir'], capture_output=True, text=True, timeout=5, check=False)
        if result.returncode == 0 and result.stdout.strip():
            common = Path(result.stdout.strip()); common = (common if common.is_absolute() else Path(repo) / common).resolve()
            name = common.parent.name if common.name == '.git' else common.name
            if name.endswith('.git'): name = name[:-4]
            if name: names.append(name.lower())
    except (OSError, subprocess.SubprocessError): pass
    try:
        result = subprocess.run(['git', '-C', str(repo), 'config', '--get', 'remote.origin.url'], capture_output=True, text=True, timeout=5, check=False)
        url = result.stdout.strip() if result.returncode == 0 else ''
        if url:
            base = url.rstrip('/').rsplit('/', 1)[-1].rsplit(':', 1)[-1]
            if base.endswith('.git'): base = base[:-4]
            if base: names.append(base.lower())
    except (OSError, subprocess.SubprocessError): pass
    return names
def _profile_from_names(names, matchers, sections=None):
    for name in names:
        for matcher in matchers:
            profile = matcher.get('profile')
            if profile in PROFILE_FILES and _matcher_name_hit(name, matcher): return profile
    return None
def detect_profile(repo, matchers=None, sections=None):
    matchers = _sanitize_profile_matchers(PROFILE_MATCHERS if matchers is None else matchers)
    repo = Path(repo)
    matched = _profile_from_names(_git_profile_names(repo), matchers)
    if matched: return matched
    names = [repo.name.lower()]
    if repo.parent and repo.parent.name: names.append(repo.parent.name.lower())
    return _profile_from_names(names, matchers) or 'none'
def _resolve_profile(profile, repo, rows=None, matchers=None):
    requested = str(profile if profile is not None else 'auto')
    if requested in ('none', ''): return 'none', None
    if requested == 'auto':
        resolved = detect_profile(repo, matchers=matchers)
        if resolved == 'none':
            scenario = detect_scenario(repo, rows)
            if scenario in PROFILE_FILES: resolved = scenario
        return (resolved if resolved in PROFILE_FILES else 'none'), None
    if requested not in PROFILE_FILES:
        return None, f"unknown profile {requested!r}; available: {', '.join(sorted(PROFILE_FILES))}"
    return requested, None
def load_reality_profile(profiles_dir, role, profile, repo, rows=None, matchers=None):
    pdir = Path(profiles_dir)
    info = {'profiles_dir': str(pdir), 'profile': 'none', 'requested': str(profile if profile is not None else 'auto'),
            'files': [], 'degraded': False, 'errors': [], 'section': None, 'content': None, 'section_sha256': None}
    if role == 'none': return info
    resolved, err = _resolve_profile(profile, repo, rows=rows, matchers=matchers)
    if err:
        info.update(profile=str(profile), degraded=True, errors=[err]); return info
    if resolved == 'none':
        info['profile'] = 'none'; return info
    info['profile'] = resolved
    parts = []
    for filename in PROFILE_FILES[resolved]:
        path = pdir / filename
        content, rerr = _read_full_doc(path, f'profile {resolved} ({filename})')
        if rerr:
            info['errors'].append(rerr); continue
        raw = content.encode('utf-8')
        info['files'].append({'name': filename, 'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)})
        parts.append(content.rstrip('\n'))
    if info['errors']:
        info['degraded'] = True; return info
    joined = '\n\n'.join(parts)
    if not joined.strip():
        info.update(degraded=True, errors=[f'profile {resolved} empty in {pdir}']); return info
    info.update(section=joined, content=joined, section_sha256=hashlib.sha256(joined.encode('utf-8')).hexdigest())
    return info

# ---------- bundle ----------
BUNDLE_PART_LIMIT = 65536; BUNDLE_DATA_SUFFIXES = {'.json', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.csv', '.tsv', '.xml', '.lock', '.txt'}
def _bundle_static_section(title, content, limit=None):
    raw = str(content or '')
    if limit is not None and _utf8_len(raw) > limit:
        raise ValueError(f'input_contract_incomplete: static fact card {title} exceeds {limit} B; refusing to truncate unique review input')
    return f'### {title}\n{raw}'
def _validate_bundle_input(patch_bytes, rows):
    try:
        patch_text = patch_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError(f'input_contract_incomplete: BASE..HEAD diff is not valid UTF-8; cannot embed lossless full diff ({exc})')
    if not rows: return patch_text
    header_map = _row_header_map(rows); seen = set()
    for line in patch_text.splitlines():
        if line.startswith('diff --git '):
            matched = _match_prod_path(line, header_map)
            if matched: seen.add(matched)
    missing = []
    for row in rows:
        path = str(row.get('path') or row.get('old_path') or '').replace('\\', '/')
        if path and path not in seen: missing.append(path)
    if missing:
        raise ValueError('input_contract_incomplete: BASE..HEAD diff missing changed paths: ' + ', '.join(missing[:10]))
    return patch_text
def _extract_symbols(source, rows, patch_text):
    ranges, hunks, cur, n, h = {}, {}, None, 0, None
    for line in patch_text.splitlines():
        if line.startswith('diff --git '): cur = None; h = None
        elif line.startswith('+++ '):
            cur = line[6:].strip() if line.startswith('+++ b/') else None; n = 0; h = None
            if cur: ranges.setdefault(cur, set()); hunks.setdefault(cur, [])
        elif cur and line.startswith('@@'):
            m = re.match(r'@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)', line)
            if m: n = int(m.group(1)); h = [n, m.group(2).strip(), []]; hunks[cur].append(h)
        elif cur is not None and line.startswith('+') and not line.startswith('+++ '): ranges[cur].add(n); h and h[2].append(n); n += 1
        elif cur is not None and line.startswith('-') and not line.startswith('--- '): a_ = max(1, n); ranges[cur].add(a_); h and h[2].append(a_)
        elif cur is not None and line.startswith(' '): n += 1
    syms, missed = [], []
    for path, lset in ranges.items():
        fp = Path(source) / path; suffix = Path(path).suffix.lower()
        if not lset or not fp.is_file():
            if lset: missed.append(path)
            continue
        if suffix == '.py':
            try: src_ = fp.read_text(encoding='utf-8', errors='replace'); tree = ast.parse(src_)
            except (SyntaxError, ValueError, OSError): missed.append(path); continue
            lines_ = src_.splitlines(); nodes = [x for x in ast.walk(tree) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]; cand = {}
            for ln in sorted({max(1, min(len(lines_), ln)) for ln in lset}):
                hits = [x for x in nodes if x.lineno <= ln <= (x.end_lineno or x.lineno)]
                if hits:
                    x = min(hits, key=lambda z: (isinstance(z, ast.ClassDef), (z.end_lineno or z.lineno) - z.lineno, -z.lineno)); cand[(x.lineno, x.end_lineno or x.lineno)] = x.name
            for (s, e), name in sorted(cand.items()): syms.append((path, name, s, e, '\n'.join(lines_[s - 1:e])))
        elif not is_doc(path) and suffix not in BUNDLE_DATA_SUFFIXES:
            try:
                if b'\x00' in fp.read_bytes()[:4096]: missed.append(path); continue
                lines_ = fp.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError: missed.append(path); continue
            for hh in hunks.get(path, []):
                lns = [max(1, min(len(lines_), x)) for x in hh[2]] or [max(1, min(len(lines_), hh[0]))]
                a, b = max(1, min(lns) - 15), max(1, min(len(lines_), max(lns) + 15))
                m = re.search(r'(?:def|class|func|function|fn|struct)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w{3,})', hh[1])
                syms.append((path, m.group(1) if m else '', a, b, '\n'.join(lines_[a - 1:b])))
    return syms, missed
def _load_test_deliverables_file(path):
    p = Path(str(path)).expanduser()
    try: raw = p.read_text(encoding='utf-8')
    except OSError as exc: raise ValueError(f'test-summary-file unavailable: {p} ({type(exc).__name__})')
    try: data = json.loads(raw)
    except ValueError as exc: raise ValueError(f'test-summary-file invalid JSON: {p}: {exc}')
    if isinstance(data, list): items = data
    elif isinstance(data, dict):
        if 'test_deliverables' in data: items = data.get('test_deliverables')
        elif 'deliverables' in data: items = data.get('deliverables')
        elif any(k in data for k in ('id', 'title')): items = [data]
        else: items = None
    else: items = None
    if not isinstance(items, list): raise ValueError(f'test-summary-file must contain a list of test_deliverables: {p}')
    out = []
    for item in items:
        if not isinstance(item, dict): raise ValueError(f'test-summary-file item must be an object: {p}')
        out.append(dict(item))
    return out

def _render_test_conclusions(test_deliverables, rows):
    lines = []
    items = [item for item in (test_deliverables or []) if isinstance(item, dict)]
    if not items:
        lines.append('(no passed test_deliverables supplied)')
    for item in items:
        lines.append(f"### Test deliverable: {item.get('id') or '-'} — {item.get('title') or '-'}")
        for key in ('id', 'title', 'status', 'head_sha', 'env', 'rounds', 'passed', 'failed', 'evidence_ref'):
            val = item.get(key)
            if key == 'title' and not val: continue
            lines.append(f"- {key}: {val if val is not None else '-'}")
        crit = item.get('criteria')
        if isinstance(crit, (dict, list)): lines.append('- criteria: ' + json.dumps(crit, ensure_ascii=False, sort_keys=True))
        else: lines.append(f"- criteria: {crit if crit not in (None, '') else '-'}")
        metrics = item.get('metrics')
        if isinstance(metrics, (dict, list)): lines.append('- metrics: ' + json.dumps(metrics, ensure_ascii=False, sort_keys=True))
        else: lines.append(f"- metrics: {metrics if metrics not in (None, '') else '-'}")
        lines.append('')
    test_files = [r for r in (rows or []) if classify_row(r) == 'test']
    if not test_files:
        lines.append('0 changed test files')
    else:
        lines.append(f'### Changed test files ({len(test_files)})')
        for r in test_files:
            lines.append(f"- {r.get('status') or r.get('kind') or 'M'} | {r.get('path')} | +{int(r.get('added', 0) or 0)}/-{int(r.get('deleted', 0) or 0)}")
    return '\n'.join(lines).rstrip()

def build_review_bundle(source, out, rows, patch_bytes, meta):
    patch = _validate_bundle_input(patch_bytes, rows); stats = meta.get('stats') or {}; sections = []
    sections.append(('0. 已通过测试结论（第 0 步首检输入）', _render_test_conclusions(meta.get('test_deliverables'), rows)))
    commits = str(meta.get('commits') or '').strip()
    if commits: sections.append(('0.1 Commits (BASE..HEAD)', commits))
    sections.append(('1. Diff', patch))
    syms, missed = _extract_symbols(source, rows, patch)
    sym_lines = []
    for path, name, a, b, code in sorted(syms, key=lambda s: (s[0], s[2], s[3])):
        head = f'### {path}:{a}-{b}' + (f' `{name}`' if name else ''); sym_lines.append(head + '\n```\n' + code + '\n```\n')
    for p in dict.fromkeys(missed): sym_lines.append(f'- [omitted/no enclosing symbol: {p}]')
    sections.append(('2. Changed symbols', '\n'.join(sym_lines) or '(no symbols extracted)'))
    static_meta = meta.get('static_review') or {}; engines = static_meta.get('engines') if isinstance(static_meta, dict) and isinstance(static_meta.get('engines'), dict) else {}
    py_res = engines.get('python') or {}; cpp_res = engines.get('cpp') or {}
    static_parts = [_bundle_static_section('4.1 Python 静态事实卡', py_res.get('fact_card_text') or '(Python static fact card unavailable)')]
    cpp_text = (cpp_res.get('card_text') or '') if isinstance(cpp_res, dict) else ''
    if not cpp_text and isinstance(cpp_res, dict): cpp_text = f"status={cpp_res.get('status')}; summary={cpp_res.get('summary', '')}"
    static_parts.append(_bundle_static_section('4.2 C++ 静态事实卡', cpp_text or '(C++ static fact card unavailable)'))
    blt = meta.get('bytelinter')
    if isinstance(blt, dict): static_parts.append(_bundle_bytelinter_section(blt))
    sections.append(('4. 静态事实卡', '\n\n'.join(static_parts)))
    ctx_parts = []
    if meta.get('mode') != 'local-light':
        ctx_parts += ['### AGENTS/CLAUDE\n' + str(meta.get('architecture') or ''), '### Topology\n' + str(meta.get('topology') or ''), '### Neighborhood\n' + str(meta.get('neighborhood') or '')]
    protocol = meta.get('protocol') or {}
    principles = (protocol.get('principles') or {}).get('content')
    charter = (protocol.get('charter') or {}).get('content')
    if principles: ctx_parts.append('### Engineering Principles（engineering-principles.md 整份直注）\n' + str(principles))
    if charter: ctx_parts.append('### Review Charter（review-charter.md 整份直注）\n' + str(charter))
    profile = meta.get('reality_profile') or {}
    if profile.get('content'): ctx_parts.append(f"### Reality Profile（{profile.get('profile')} · profiles/*.md 整份直注）\n" + str(profile.get('content')))
    if ctx_parts: sections.append(('5. 上下文与协议/画像（整份直注）', '\n\n'.join(ctx_parts)))
    diff_sha = hashlib.sha256(patch.encode('utf-8')).hexdigest()
    meta_lines = [f"# Review bundle ({str(meta.get('base', ''))[:12]}..{str(meta.get('head', ''))[:12]})"]
    if meta.get('system_context'): meta_lines.append(f"- 系统定位与兜底: {meta.get('system_context')}")
    meta_lines += [
        f"- BASE..HEAD: {meta.get('base')} .. {meta.get('head')}；{stats.get('files', len(rows))} files, +{stats.get('added_lines', 0)}/-{stats.get('deleted_lines', 0)} lines",
        f"- Gate: {meta.get('gate')} — {meta.get('gate_reason')}",
        f"- Scenario: {meta.get('scenario')}；profile={meta.get('profile', 'none')}；mode={meta.get('mode')}；role={meta.get('role')}；effective_level={meta.get('effective_level')}；floor={meta.get('floor_level')}",
        f"- Stats: prod_files={meta.get('prod_files_count')}, prod_added={meta.get('prod_added')}, prod_deleted={meta.get('prod_deleted')}, test_files={meta.get('test_files_count')}, test_added={meta.get('test_added')}, test_deleted={meta.get('test_deleted')}",
        f"- Triage: median={meta.get('dpsk_median_level')} called={meta.get('triage_called')} fallback={meta.get('triage_fallback')} skipped_by_flag={meta.get('triage_skipped_by_flag')} error_types={meta.get('triage_error_types')}",
        f"- Diff 完整性: {_utf8_len(patch)} B, sha256={diff_sha}（整份 BASE..HEAD diff，无截断）",
        '- 只读审查输入：禁止重跑全量 git diff；bundle 已含完整改动 diff、全部改动符号与完整静态事实卡。', '', '## TOC']
    toc_header = len(meta_lines) + len(sections) + 2; offsets, cur_line = [], toc_header
    for sec_title, sec_body in sections: offsets.append(cur_line); cur_line += sec_body.count('\n') + 3
    doc = list(meta_lines) + [f'- L{off}: {sec_title}' for (sec_title, _), off in zip(sections, offsets)] + ['']
    for sec_title, sec_body in sections: doc.extend([f'## {sec_title}', sec_body, ''])
    body = '\n'.join(doc).rstrip('\n') + '\n'; out_path = Path(out) / 'review_bundle.md'; out_path.write_text(body, encoding='utf-8')
    return {'bundle_path': str(out_path), 'bundle_bytes': _utf8_len(body), 'bundle_lines': body.count('\n'), 'diff_sha256': diff_sha, 'diff_bytes': _utf8_len(patch)}

# ---------- main API ----------
@dataclass
class PrepResult:
    repo: str; base_sha: str; head_sha: str; merge_base: str; out_dir: str; mode: str; scope: str | None; gate: str; gate_reason: str
    rows: list = field(default_factory=list); stats: dict = field(default_factory=dict); cls: dict = field(default_factory=dict)
    prod_added: int = 0; prod_deleted: int = 0; test_added: int = 0; test_deleted: int = 0; net_prod: int = 0; effective_max_net: int | None = None
    scenario: str = 'unknown'; code_floor: dict = field(default_factory=dict); level_hint: dict = field(default_factory=dict); level_escalation: dict | None = None; effective_level: str | None = None
    role: str = 'none'; profile: str = 'none'; dpsk_level: str | None = None; dpsk_median_level: str | None = None; dpsk_votes: list = field(default_factory=list)
    dpsk_reason: str = ''; dpsk_triggers: list = field(default_factory=list); triage_fallback: bool = False; triage_skipped_by_flag: bool = False; triage_error_types: list = field(default_factory=list)
    fallback_floor: str | None = None; triage_called: bool = False; diff_truncated: bool = False; keyword_hints: list = field(default_factory=list)
    static_review: dict = field(default_factory=dict); bytelinter: dict | None = None; protocol: dict = field(default_factory=dict); reality_profile: dict = field(default_factory=dict)
    test_deliverables: list = field(default_factory=list)
    bundle_path: str = ''; bundle_bytes: int = 0; bundle_lines: int = 0; commits: str = ''; ast_unchanged_files: list = field(default_factory=list)
    ast_no_semantic_drift: bool = False; prev_head: str | None = None; system_context: str = ''
    def to_dict(self):
        data = asdict(self); data['repo'] = str(self.repo)
        sr = json.loads(json.dumps(data.get('static_review') or {}))
        for eng in (sr.get('engines') or {}).values():
            if isinstance(eng, dict): eng.pop('fact_card_text', None); eng.pop('card_text', None)
        data['static_review'] = sr
        data['triage'] = {'called': self.triage_called, 'dpsk_votes': self.dpsk_votes, 'dpsk_level': self.dpsk_level, 'dpsk_median_level': self.dpsk_median_level, 'dpsk_triggers': self.dpsk_triggers, 'dpsk_reason': self.dpsk_reason, 'diff_truncated': self.diff_truncated, 'triage_fallback': self.triage_fallback, 'triage_skipped_by_flag': self.triage_skipped_by_flag, 'fallback_floor': self.fallback_floor, 'triage_error_types': self.triage_error_types}
        data['bundle_parts'] = [self.bundle_path] if self.bundle_path else []; data['repo_root'] = str(self.repo)
        return data
    def __getitem__(self, key): return getattr(self, key)

def prepare_review_pack(repo, base, head='HEAD', out=None, *, mode='full', scope=None, max_net=None, no_bloat_gate=False, min_level=None, level='auto', role='none',
                        no_llm_triage=False, triage_timeout=60.0, triage_model=None, skip_static=False, cpp_fact_card=None, profile='auto',
                        principles_file=None, charter_file=None, profiles_dir=None, test_deliverables=None, test_summary_file=None,
                        repomap=None, static_python=None, static_root=None, prev_head=None, system_context=None, single_if_light=False) -> PrepResult:
    tmp_problem = _tmp_path_error('--repo', repo) or _tmp_path_error('--out', out)
    if tmp_problem: raise ValueError(tmp_problem)
    repomap_path = Path(repomap).expanduser() if repomap is not None else REPOMAP
    static_python_path = Path(static_python).expanduser() if static_python is not None else STATIC_PYTHON
    static_root_path = Path(static_root).expanduser() if static_root is not None else STATIC_ROOT
    principles_path = Path(principles_file).expanduser() if principles_file is not None else PRINCIPLES_FILE
    charter_path = Path(charter_file).expanduser() if charter_file is not None else CHARTER_FILE
    profiles_dir_path = Path(profiles_dir).expanduser() if profiles_dir is not None else PROFILES_DIR
    deliverables = []
    if test_deliverables is not None:
        if not isinstance(test_deliverables, (list, tuple)): raise ValueError('test_deliverables must be a list of dicts')
        for item in test_deliverables:
            if not isinstance(item, dict): raise ValueError('test_deliverables item must be a dict')
            deliverables.append(dict(item))
    if test_summary_file is not None:
        deliverables.extend(_load_test_deliverables_file(test_summary_file))
    if mode not in ('full', 'incremental', 'local-light'): raise ValueError(f'invalid mode: {mode!r}')
    if scope not in (None, 'small', 'medium', 'large'): raise ValueError(f'invalid scope: {scope!r}')
    repo_path = Path(str(repo)).expanduser().resolve()
    root = Path(text(git(repo_path, 'rev-parse', '--show-toplevel')).strip() or str(repo_path)).resolve()
    explicit_out = Path(str(out)).expanduser().resolve() if out is not None else None
    if explicit_out is not None and (explicit_out == root or root in explicit_out.parents): raise ValueError('--out must be outside the repository (read-only workspace)')
    base_sha = text(git(root, 'rev-parse', '--verify', '--end-of-options', str(base) + '^{commit}')).strip()
    head_sha = text(git(root, 'rev-parse', '--verify', '--end-of-options', str(head) + '^{commit}')).strip()
    merge_base = text(git(root, 'merge-base', base_sha, head_sha)).strip()
    out_path = explicit_out if explicit_out is not None else Path(_default_artifact_out(root, base_sha, head_sha)).resolve()
    if out_path == root or root in out_path.parents: raise ValueError('--out must be outside the repository (read-only workspace)')
    out_path.mkdir(parents=True, exist_ok=True)
    rows, stats = changed_files(root, base_sha, head_sha)
    patch = git(root, 'diff', '--no-ext-diff', '--no-textconv', '--binary', '-M', '--src-prefix=a/', '--dst-prefix=b/', base_sha, head_sha, '--') if rows else b''
    cls = classify_rows(rows); prod_added, prod_deleted = cls['prod_added'], cls['prod_deleted']; net_prod = prod_added - prod_deleted
    test_added, test_deleted = cls['test_added'], cls['test_deleted']; scenario = detect_scenario(root, rows)
    missing_scope = scope is None and max_net is None and not no_bloat_gate
    if max_net is not None: effective_max_net = int(max_net)
    elif scope in SCENARIO_BLOAT_THRESHOLDS.get(scenario, {}): effective_max_net = SCENARIO_BLOAT_THRESHOLDS[scenario][scope]
    elif scope: effective_max_net = BLOAT_THRESHOLDS[scope]
    else: effective_max_net = None
    gate, reason = 'PASS', 'snapshot accepted; semantic review still required'
    if (str(head) == 'HEAD' and git(root, 'ls-files', '-u')) or re.search(rb'^[+ ]\s*(?:<<<<<<<|>>>>>>>)', patch, re.M):
        gate, reason = 'REJECT_CONFLICT', 'unmerged index or conflict markers in HEAD diff'
    elif missing_scope:
        gate = 'REJECT_MISSING_SCOPE'; reason = '缺少任务规模打标 [scope:small|medium|large]：请退回派单方补齐后重提（或显式 --max-net <N>；审外部同事 MR 可显式 --no-bloat-gate）；本次 0 Token 未调用分诊'
    elif not rows: gate, reason = 'REJECT_EMPTY', 'BASE..HEAD contains no changed files'
    elif not no_bloat_gate and effective_max_net is not None and net_prod > effective_max_net:
        gate = 'REJECT_BLOAT'; reason = f'net_prod={net_prod} > effective_max_net={effective_max_net} (scope={scope}, prod_added={prod_added}, prod_deleted={prod_deleted})；一键打回 A2 瘦身/拆分后再提审'
    protocol_full = load_protocol(role, principles_path, charter_path)
    profile_full = load_reality_profile(profiles_dir_path, role, profile, root, rows=rows)
    if gate == 'PASS' and role != 'none':
        if protocol_full.get('degraded'):
            gate, reason = 'REJECT_PROTOCOL', '; '.join(protocol_full.get('errors') or []) or 'protocol degraded'
        elif profile_full.get('degraded'):
            gate, reason = 'REJECT_PROFILE', '; '.join(profile_full.get('errors') or []) or 'reality profile degraded'
    floor = compute_code_floor(rows, stats); keyword_hints = scan_keyword_hints(patch, rows) if rows else []
    min_level_val = max_level(min_level, None if level in (None, 'auto') else level)
    commits = ''
    try:
        cl = [ln for ln in text(git(root, 'log', '--no-decorate', '--format=- %h %s', f'{base_sha}..{head_sha}')).strip().splitlines() if ln]
        commits = '\n'.join(cl)
    except Exception: commits = ''
    arch = topo = neighbors = ''; static = {'status': 'skipped', 'exit_code': None, 'summary': 'pre-entry gate rejected', 'engines': {}}; bytelinter = None
    source_ctx = tempfile.TemporaryDirectory(prefix='review-head-', dir=str(out_path)) if gate == 'PASS' else None
    try:
        source = Path(source_ctx.name) if source_ctx is not None else root
        if gate == 'PASS':
            unsupported = snapshot(root, head_sha, source)
            if mode != 'local-light': arch, topo, neighbors = architecture(source, rows), topology(source, rows, repomap=repomap_path), neighborhood(source, rows)
            static = static_review(root, source, out_path, base_sha, head_sha, rows, skip_static, unsupported, patch_bytes=patch, cpp_fact_card=cpp_fact_card,
                                   static_python=static_python_path, static_root=static_root_path)
            bytelinter = _bytelinter_summary(out_path, rows, cpp_fact_card, base_sha, head_sha, patch, source=source)
            if isinstance(static, dict) and static.get('exit_code') == 2: gate, reason = 'REJECT_STATIC_EXIT2', str(static.get('summary') or '')
        if gate == 'PASS':
            triage = run_dpsk_triage(root, base_sha, head_sha, rows, floor, argparse.Namespace(no_llm_triage=no_llm_triage, triage_timeout=triage_timeout, triage_model=triage_model), keyword_hints, scenario)
        else:
            triage = _skipped_triage('skipped: gate ' + gate, scenario)
        if gate in ('REJECT_BLOAT', 'REJECT_MISSING_SCOPE', 'REJECT_PROTOCOL', 'REJECT_PROFILE'): final_level = None
        elif floor['level'] == 'no_code_diff': final_level = 'no_code_diff'
        else: final_level = max_level(floor['level'], triage.get('dpsk_median_level') or triage.get('fallback_floor'), min_level_val)
        bundle_role = role
        if single_if_light and gate == 'PASS' and role == 'a3' and final_level in ('L0', 'L1') and mode == 'full':
            bundle_role = 'single'
        ctx_text = str(system_context).strip() if system_context is not None else ''
        if not ctx_text: ctx_text = SCENARIO_DESCRIPTIONS.get(scenario, SCENARIO_DESCRIPTIONS['unknown'])
        ast_info = _ast_drift(root, base_sha, head_sha, prev_head)
        meta = {'base': base_sha, 'head': head_sha, 'stats': stats, 'commits': commits, 'mode': mode, 'gate': gate, 'gate_reason': reason, 'scenario': scenario, 'role': bundle_role,
                'profile': profile_full.get('profile', 'none'), 'effective_level': final_level, 'floor_level': floor['level'], 'prod_files_count': cls['prod_files_count'], 'prod_added': prod_added, 'prod_deleted': prod_deleted,
                'test_files_count': cls['test_files_count'], 'test_added': test_added, 'test_deleted': test_deleted, 'dpsk_median_level': triage.get('dpsk_median_level'),
                'triage_called': bool(triage.get('called')), 'triage_fallback': bool(triage.get('triage_fallback')), 'triage_skipped_by_flag': bool(triage.get('triage_skipped_by_flag')),
                'triage_error_types': list(triage.get('triage_error_types') or []), 'static_review': static, 'bytelinter': bytelinter, 'architecture': arch, 'topology': topo,
                'neighborhood': neighbors, 'protocol': protocol_full, 'reality_profile': profile_full, 'system_context': ctx_text, 'test_deliverables': deliverables}
        if gate == 'PASS':
            bundle = build_review_bundle(source, out_path, rows, patch, meta)
        else:
            out_path.mkdir(parents=True, exist_ok=True); bundle = build_review_bundle(root, out_path, rows, patch, meta)
    finally:
        if source_ctx is not None: source_ctx.cleanup()
    level_hint = {'level': f"{floor['level']} (deterministic floor)", 'reasons': floor['reasons']}; level_escalation = None
    if min_level_val:
        ranks = {'L0': 0, 'L1': 1, 'L2': 2, 'L3': 3}; escalated = ranks.get(min_level_val, 0) > ranks.get(floor['level'], 0)
        level_escalation = {'min_level': min_level_val, 'auto_level': floor['level'], 'effective_level': final_level, 'escalated': escalated}
    return PrepResult(repo=str(root), base_sha=base_sha, head_sha=head_sha, merge_base=merge_base, out_dir=str(out_path), mode=mode, scope=scope, gate=gate, gate_reason=reason,
        rows=rows, stats=stats, cls={k: v for k, v in cls.items() if not k.endswith('_files')}, prod_added=prod_added, prod_deleted=prod_deleted, test_added=test_added, test_deleted=test_deleted,
        net_prod=net_prod, effective_max_net=effective_max_net, scenario=scenario, code_floor=floor, level_hint=level_hint, level_escalation=level_escalation, effective_level=final_level,
        role=bundle_role, profile=profile_full.get('profile', 'none'), dpsk_level=triage.get('dpsk_level'), dpsk_median_level=triage.get('dpsk_median_level'), dpsk_votes=triage.get('dpsk_votes') or [],
        dpsk_reason=str(triage.get('dpsk_reason') or ''), dpsk_triggers=triage.get('dpsk_triggers') or [], triage_fallback=bool(triage.get('triage_fallback')),
        triage_skipped_by_flag=bool(triage.get('triage_skipped_by_flag')), triage_error_types=list(triage.get('triage_error_types') or []), fallback_floor=triage.get('fallback_floor'),
        triage_called=bool(triage.get('called')), diff_truncated=bool(triage.get('diff_truncated')), keyword_hints=keyword_hints, static_review=static, bytelinter=bytelinter,
        protocol=protocol_full, reality_profile=profile_full, test_deliverables=deliverables,
        bundle_path=bundle['bundle_path'], bundle_bytes=bundle['bundle_bytes'], bundle_lines=bundle['bundle_lines'],
        commits=commits, ast_unchanged_files=ast_info['ast_unchanged_files'], ast_no_semantic_drift=ast_info['ast_no_semantic_drift'], prev_head=prev_head, system_context=ctx_text)

def _min_level_arg(value):
    lv = str(value).strip().upper()
    if lv not in ('L1', 'L2', 'L3'): raise argparse.ArgumentTypeError(f'invalid level {value!r}; choose L1, L2, or L3')
    return lv
def main(argv=None):
    parser = argparse.ArgumentParser(prog='prep_review_pack.py', description='A0 read-only review pack (single review_bundle.md)')
    parser.add_argument('--repo', required=True, type=Path); parser.add_argument('--base', required=True); parser.add_argument('--head', default='HEAD')
    parser.add_argument('--prev-head', default=None); parser.add_argument('--out', type=Path); parser.add_argument('--mode', choices=['full', 'incremental', 'local-light'], default='full')
    parser.add_argument('--skip-static', action='store_true'); parser.add_argument('--json', action='store_true'); parser.add_argument('--level', choices=['auto', 'L0', 'L1', 'L2', 'L3'], default='auto')
    parser.add_argument('--no-llm-triage', '--no-triage', dest='no_llm_triage', action='store_true'); parser.add_argument('--triage-timeout', type=float, default=60.0)
    parser.add_argument('--triage-model', default=None); parser.add_argument('--min-level', type=_min_level_arg, default=None); parser.add_argument('--scope', choices=['small', 'medium', 'large'], default=None)
    parser.add_argument('--max-net', type=int, default=None); parser.add_argument('--no-bloat-gate', action='store_true'); parser.add_argument('--role', choices=['none', 'single', 'a3', 'a4'], default='none')
    parser.add_argument('--profile', default='auto'); parser.add_argument('--principles-file', type=Path, default=None); parser.add_argument('--charter-file', type=Path, default=None)
    parser.add_argument('--profiles-dir', type=Path, default=None); parser.add_argument('--test-summary-file', type=Path, default=None)
    parser.add_argument('--repomap', type=Path, default=None); parser.add_argument('--static-python', type=Path, default=None); parser.add_argument('--static-root', type=Path, default=None); parser.add_argument('--cpp-fact-card', type=Path, default=None)
    parser.add_argument('--system-context', default=None)
    args = parser.parse_args(argv)
    for flag, value in (('--repo', args.repo), ('--out', args.out)):
        problem = _tmp_path_error(flag, value)
        if problem: print(f'ERROR: {problem}', file=sys.stderr); return 2
    try:
        result = prepare_review_pack(args.repo, args.base, args.head, out=args.out, mode=args.mode, scope=args.scope, max_net=args.max_net, no_bloat_gate=args.no_bloat_gate,
            min_level=args.min_level, level=args.level, role=args.role, no_llm_triage=args.no_llm_triage, triage_timeout=args.triage_timeout, triage_model=args.triage_model,
            skip_static=args.skip_static, cpp_fact_card=args.cpp_fact_card, profile=args.profile, principles_file=args.principles_file, charter_file=args.charter_file,
            profiles_dir=args.profiles_dir, test_summary_file=args.test_summary_file, repomap=args.repomap, static_python=args.static_python, static_root=args.static_root,
            prev_head=args.prev_head, system_context=args.system_context)
        payload = result.to_dict()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr); return 2
    if args.json: print(json.dumps(payload, ensure_ascii=False))
    else: print(f"{payload['gate']}: {payload['bundle_path']}")
    return 0 if payload['gate'] == 'PASS' else 2
if __name__ == '__main__': sys.exit(main())
