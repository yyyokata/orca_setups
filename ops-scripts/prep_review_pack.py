#!/usr/bin/env python3
"""Read-only BASE..HEAD review evidence pack and authoritative review-level gate (stdlib).

Combines a deterministic hard floor, a lightweight diff keyword scan, and an
optional semantic triage call over the real diff. Channel settings come from
environment variables or local config; no credentials or model names are
bundled here.
"""
import argparse
import codecs
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

def _load_local_profile():
    path = os.environ.get('ORCA_LOCAL_PROFILE') or os.path.expanduser('~/.orca/local-profile.json')
    if not path:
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
    return {k: v for k, v in raw.items() if isinstance(k, str) and k and isinstance(v, str) and v}

def _sanitize_profile_matchers(raw):
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get('profile'), str) or not item['profile']:
            continue
        lists = {key: [v.lower() for v in item.get(key, []) if isinstance(v, str) and v]
                 if isinstance(item.get(key), list) else [] for key in ('substrings', 'tokens')}
        if lists['substrings'] or lists['tokens']:
            out.append({'profile': item['profile'], **lists})
    return out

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

def _env_path(name, default):
    return Path(os.environ.get(name) or default).expanduser()

REPOMAP = _env_path('ORCA_REPOMAP', _CFG.get('repomap') or Path(__file__).resolve().with_name('repomap.py'))
STATIC_PYTHON = _env_path('STATIC_REVIEW_PYTHON', _CFG.get('static_python') or '/tmp/static-review-env/bin/python')
STATIC_ROOT = _env_path('STATIC_REVIEW_ROOT', _CFG.get('static_root') or Path.home() / '.agents' / 'skills' / 'static-review')
PROTOCOL_FILE = _env_path('ORCA_REVIEW_PROTOCOL', _cfg_path('protocol_file', 'protocol')
                          or Path(__file__).resolve().with_name('code-review-protocol.md'))
REALITY_PROFILE_FILE = _env_path('ORCA_REALITY_PROFILE', _cfg_path('profile_file', 'reality_profile', 'reality_profile_file', 'profile')
                                 or Path(__file__).resolve().with_name('production-reality-profile.md'))
PACK_LIMIT = 32 * 1024
ARCH_RENDER_LIMIT = 4200
GATE_REASON_LIMIT = 1000
STATIC_RENDER_LIMIT = 1800
TOPO_RENDER_LIMIT = 2000
NEIGHBORS_RENDER_LIMIT = 1000
TRIAGE_DIFF_LIMIT = 24000

DOC_SUFFIXES = {'.md', '.markdown', '.rst', '.adoc', '.org',
                '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico', '.pdf'}
DOC_TXT_NAMES = {'README.TXT', 'LICENSE.TXT', 'CHANGELOG.TXT', 'NOTICE.TXT',
                 'AUTHORS.TXT', 'CONTRIBUTING.TXT', 'HISTORY.TXT'}
DOC_STEMS = {'README', 'CHANGELOG', 'LICENSE', 'NOTICE', 'AUTHORS', 'CONTRIBUTING', 'HISTORY'}
DOC_DIR_RE = re.compile(r'(^|/)docs?/', re.I)
PROD_TXT_RE = re.compile(r'(^|/)(?:cmakelists|requirements[^/]*|constraints[^/]*)\.txt$', re.I)
TEST_DIR_RE = re.compile(
    r'(^|/)(tests?|__tests__|fixtures?|testdata|unit_tests?|integration_tests?|e2e)/', re.I)
TEST_FILE_RES = (
    re.compile(r'(^|/)test_[^/]+$', re.I), re.compile(r'_tests?\.[^/.]+$', re.I),
    re.compile(r'\.test\.[^/.]+$', re.I), re.compile(r'\.spec\.[^/.]+$', re.I),
    re.compile(r'(^|/)conftest\.py$', re.I),
)
AUDIT_PUBLIC_SAFETY_RE = re.compile(r'audit[-_]public[-_]safety', re.I)
NORM_DOC_RE = re.compile(r'(^|/)(?:(?:AGENTS|SKILL)\.md|shared-rules/)', re.I)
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
LEVEL_ORDER = ('no_code_diff', 'L0', 'L1', 'L2', 'L3')
LEVEL_RANK = {level: rank for rank, level in enumerate(LEVEL_ORDER)}
DEFAULT_SEAT_PLAN = {
    'no_code_diff': 'skip_llm_review',
    'L0': '1x fast-strong:medium',
    'L1': '1x strong:high',
    'L2': '2x heterogeneous strong (Find + Verify)',
    'L3': '2x Find + Verify',
}
DIFF_L3_KEYWORD_RE = re.compile(
    r'std::(?:shared_|recursive_|timed_)?mutex'
    r'|std::(?:lock_guard|unique_lock|scoped_lock|condition_variable|atomic|call_once)'
    r'|pthread_(?:mutex|rwlock|cond|spin)'
    r'|folly::Synchronized|absl::Mutex|\b(?:spinlock|rwlock)\b'
    r'|cuda(?:Stream|Event|Graph|Malloc|Free|MemcpyAsync|DeviceSynchronize)'
    r'|(?:c10|at)::cuda::CUDAStream|\bCUDAGraph\b'
    r'|threading\.(?:R?Lock|Condition|Semaphore)'
    r'|(?:multiprocessing|asyncio)\.Lock|fcntl\.(?:flock|lockf)')
COMMENT_PREFIXES = ('//', '#', '/*', '*', '--')
DISABLED_LOG_VALUES = {'', '.', 'none', 'off', 'false', '0', 'disabled'}
ANCHOR_ORDER = {
    'single': ('gate0', 'common', 'subjects', 'a3', 'a4', 'tiers', 'l1', 'matrix', 'discipline'),
    'a3': ('gate0', 'common', 'subjects', 'a3', 'tiers', 'matrix', 'discipline'),
    'a4': ('gate0', 'common', 'subjects', 'a4', 'tiers', 'matrix', 'discipline'),
}

def _merge_seat_plan(cfg):
    plan = dict(DEFAULT_SEAT_PLAN)
    raw = cfg.get('seat_plan') if isinstance(cfg, dict) else None
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in plan and isinstance(value, str) and value.strip():
                plan[key] = value.strip()
    return plan

SEAT_PLAN = _merge_seat_plan(_CFG)

def run(cmd, cwd, timeout=30):
    return subprocess.run([str(x) for x in cmd], cwd=cwd, capture_output=True, timeout=timeout, check=False)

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
    return bool(TEST_DIR_RE.search(norm)) or any(p.search(norm) for p in TEST_FILE_RES)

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
    buckets = {'prod': [], 'test': [], 'doc': []}
    for row in rows:
        buckets[classify_row(row)].append(row)
    prod_files = buckets['prod']
    prod_added = sum(int(r.get('added', 0) or 0) for r in prod_files)
    prod_deleted = sum(int(r.get('deleted', 0) or 0) for r in prod_files)
    pure_delete = bool(prod_files) and all(
        int(r.get('added', 0) or 0) == 0 and not r.get('binary', False)
        and (int(r.get('deleted', 0) or 0) > 0 or r.get('kind') == 'deleted') for r in prod_files)
    return {
        'prod_files': prod_files, 'test_files': buckets['test'], 'doc_files': buckets['doc'],
        'prod_files_count': len(prod_files), 'prod_added': prod_added, 'prod_deleted': prod_deleted,
        'test_files_count': len(buckets['test']), 'doc_files_count': len(buckets['doc']),
        'test_only': bool(rows) and not prod_files and bool(buckets['test']),
        'doc_only': bool(rows) and not prod_files and not buckets['test'] and bool(buckets['doc']),
        'pure_delete': pure_delete,
    }

def max_level(*levels):
    best = None
    for level in levels:
        if level and level in LEVEL_RANK and (best is None or LEVEL_RANK[level] > LEVEL_RANK[best]):
            best = level
    return best

def _l2_infra_for_rows(prod_files):
    hits = []
    for row in prod_files:
        old, new = row.get('old_path'), row.get('path') or ''
        if old and _is_prod_path(old) and not _is_prod_path(new):
            hits.append(f'{old} -> {new} [prod to non-prod rename]')
        for key in ('path', 'old_path'):
            name = row.get(key)
            if name and any(p.search(str(name).replace('\\', '/')) for p in L2_INFRA_PATTERNS):
                hits.append(name)
    return sorted(set(hits))

def compute_code_floor(rows, stats, mode='full'):
    stats = stats or {}
    cls = classify_rows(rows)
    prod_files = cls['prod_files']
    total_added = sum(int(r.get('added', 0) or 0) for r in rows) if stats.get('added_lines') is None else stats['added_lines']
    total_deleted = sum(int(r.get('deleted', 0) or 0) for r in rows) if stats.get('deleted_lines') is None else stats['deleted_lines']
    paths = [str(n).replace('\\', '/') for row in rows for n in (row.get('path'), row.get('old_path')) if n]
    has_audit = any(AUDIT_PUBLIC_SAFETY_RE.search(p) for p in paths)
    has_norm_doc = any(NORM_DOC_RE.search(p) for p in paths)
    l2_infra = _l2_infra_for_rows(prod_files)
    added_prod = any(r.get('kind') == 'added' for r in prod_files)
    low_risk = ((cls['doc_only'] and not has_norm_doc)
                or (cls['pure_delete'] and cls['test_files_count'] == 0 and not has_norm_doc))
    reasons = [
        f"{len(rows)} files, +{total_added}/-{total_deleted} lines (net {total_added - total_deleted})",
        f"prod: {cls['prod_files_count']} files, prod_added={cls['prod_added']}, prod_deleted={cls['prod_deleted']}; "
        f"test={cls['test_files_count']}, doc={cls['doc_files_count']}",
    ]
    if not rows:
        level, reasons = 'no_code_diff', reasons + ['empty diff -> no_code_diff']
    elif has_audit or cls['prod_added'] > 800 or cls['prod_files_count'] > 15:
        level = 'L3'
        reasons += [t for cond, t in (
            (has_audit, 'audit-public-safety path -> L3'),
            (cls['prod_added'] > 800, f"prod_added > 800 ({cls['prod_added']})"),
            (cls['prod_files_count'] > 15, f"prod_files_count > 15 ({cls['prod_files_count']})")) if cond]
    elif (l2_infra or (mode == 'incremental' and (added_prod or cls['prod_added'] > 200))
          or (mode == 'full' and (cls['prod_files_count'] >= 2 or cls['prod_added'] > 80))):
        level = 'L2'
        reasons += [t for cond, t in (
            (bool(l2_infra), 'L2 infra paths: ' + ', '.join(l2_infra)),
            (mode == 'incremental' and added_prod, 'incremental adds production file -> L2'),
            (mode == 'incremental' and cls['prod_added'] > 200, f"incremental prod_added > 200 ({cls['prod_added']})"),
            (mode == 'full' and cls['prod_files_count'] >= 2, f"prod_files_count >= 2 ({cls['prod_files_count']})"),
            (mode == 'full' and cls['prod_added'] > 80, f"prod_added > 80 ({cls['prod_added']})")) if cond]
    elif (cls['test_only'] or cls['test_files_count'] > 0 or has_norm_doc
          or (mode == 'incremental' and cls['prod_files_count'] > 0 and cls['prod_added'] > 0)):
        level = 'L1'
        reasons += [t for cond, t in (
            (cls['test_only'] or cls['test_files_count'] > 0, 'test files present -> L1'),
            (has_norm_doc, 'norm/skill doc path -> L1'),
            (mode == 'incremental' and cls['prod_files_count'] > 0 and cls['prod_added'] > 0, 'incremental production edit -> L1')) if cond]
    else:
        level = 'L0'
        reasons.append('doc_only -> L0' if cls['doc_only'] else
                       'pure delete (prod_added == 0) -> L0' if cls['pure_delete'] else
                       'isolated small production change -> L0')
    return {'level': level, 'reasons': reasons, 'l2_infra_paths': l2_infra,
            'has_audit_public_safety': has_audit, 'has_norm_doc': has_norm_doc,
            'is_low_risk_fallback_eligible': bool(low_risk)}

def _decode_diff_header(header):
    def unquote(match):
        try:
            return codecs.escape_decode(match.group(1).encode('utf-8'))[0].decode('utf-8', 'replace')
        except Exception:
            return match.group(0)
    return re.sub(r'"((?:[^"\\]|\\.)*)"', unquote, header)

def _prod_header_map(rows):
    headers = {}
    for row in rows:
        if classify_row(row) != 'prod':
            continue
        old = str(row.get('old_path') or row.get('path') or '').replace('\\', '/')
        new = str(row.get('path') or row.get('old_path') or '').replace('\\', '/')
        if old and new:
            headers[f'a/{old} b/{new}'] = new
    return headers

def _match_prod_path(header, headers):
    decoded = _decode_diff_header(header)
    if decoded.startswith('diff --git '):
        decoded = decoded[len('diff --git '):]
    return headers.get(decoded)

def scan_keyword_level(patch_bytes, rows):
    hits, l3_hit, l2_hit = [], False, False
    for row in rows:
        names = [str(n).replace('\\', '/') for n in (row.get('path'), row.get('old_path')) if n]
        is_prod = classify_row(row) == 'prod'
        for name in names:
            if AUDIT_PUBLIC_SAFETY_RE.search(name):
                l3_hit = True; hits.append(f'{name}: audit-public-safety path')
            if is_prod and any(p.search(name) for p in L2_INFRA_PATTERNS):
                l2_hit = True; hits.append(f'{name}: L2 infra gate path')
    prod_headers = _prod_header_map(rows)
    current = None
    for raw_line in patch_bytes.splitlines():
        line = text(raw_line)
        if line.startswith('diff --git '):
            current = _match_prod_path(line, prod_headers)
            continue
        if current is None or not line.startswith(('+', '-')):
            continue
        if line.startswith(('+++ b/', '+++ "b/', '+++ /dev/null', '--- a/', '--- "a/', '--- /dev/null')):
            continue
        if line[1:].lstrip().startswith(COMMENT_PREFIXES):
            continue
        match = DIFF_L3_KEYWORD_RE.search(line[1:])
        if match:
            l3_hit = True
            hits.append(f'{current.rsplit("/", 1)[-1]}: {match.group(0)}')
    level = 'L3' if l3_hit else ('L2' if l2_hit else 'L0')
    return level, list(dict.fromkeys(hits))[:10]

def _crop_diff(patch_bytes, rows):
    prod_headers = _prod_header_map(rows)
    sections, current = [], []
    for line in patch_bytes.splitlines(keepends=True):
        if line.startswith(b'diff --git ') and current:
            sections.append(b''.join(current)); current = []
        current.append(line)
    if current:
        sections.append(b''.join(current))
    prod_sections, other_sections = [], []
    for section in sections:
        header = text(section.split(b'\n', 1)[0])
        (prod_sections if _match_prod_path(header, prod_headers) else other_sections).append(section)
    picked, used, truncated = [], 0, False
    for section in prod_sections + other_sections:
        remaining = TRIAGE_DIFF_LIMIT - used
        if len(section) <= remaining:
            picked.append(section); used += len(section)
            continue
        truncated = True
        if remaining > 0:
            prefix = _utf8_prefix(text(section), remaining).encode('utf-8')
            picked.append(prefix); used += len(prefix)
        break
    return b''.join(picked), truncated

def _triage_diff(repo, base, head, rows):
    common = ('--no-ext-diff', '--no-textconv', '-M', '--src-prefix=a/', '--dst-prefix=b/', base, head, '--')
    cropped, truncated = _crop_diff(git(repo, 'diff', '-W', *common), rows)
    if not truncated:
        return cropped, False
    return _crop_diff(git(repo, 'diff', '-U10', *common), rows)

def _load_claude_settings():
    try:
        data = json.loads((Path.home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _triage_channel(args):
    settings = _load_claude_settings()
    env = settings.get('env') if isinstance(settings.get('env'), dict) else {}
    base_url = (os.environ.get('ORCA_TRIAGE_BASE_URL') or os.environ.get('ANTHROPIC_BASE_URL')
                or env.get('ANTHROPIC_BASE_URL') or '')
    token = (os.environ.get('ORCA_TRIAGE_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')
             or os.environ.get('ANTHROPIC_API_KEY') or env.get('ANTHROPIC_AUTH_TOKEN') or '')
    model = (getattr(args, 'triage_model', None) or os.environ.get('ORCA_TRIAGE_MODEL')
             or _CFG.get('triage_model') or os.environ.get('ANTHROPIC_SMALL_FAST_MODEL')
             or env.get('ANTHROPIC_SMALL_FAST_MODEL') or os.environ.get('ANTHROPIC_DEFAULT_HAIKU_MODEL')
             or env.get('ANTHROPIC_DEFAULT_HAIKU_MODEL') or settings.get('model') or '')
    return str(base_url).strip(), str(token).strip(), str(model).strip()

def _triage_prompt(diff_bytes, rows, truncated):
    cls = classify_rows(rows)
    stats = (f"prod_files={cls['prod_files_count']}, prod_added={cls['prod_added']}, "
             f"prod_deleted={cls['prod_deleted']}, test_files={cls['test_files_count']}, "
             f"doc_files={cls['doc_files_count']}")
    return (
        '你是代码审阅档位分诊器。只根据下面的真实 git diff 判断本次改动所需审阅档位。\n'
        '只返回严格 JSON（不要 markdown 代码块、不要额外解释）：\n'
        '{"level":"L0|L1|L2|L3","triggers":["..."],"reason":"简短原因"}\n\n'
        '档位语义标准：\n'
        '- L3：锁/互斥/原子操作/并发共享状态/显存/CUDA Stream&Graph/对象生命周期/异步竞态/推理主链路/公共接口与 ABI 破坏/脱敏鉴权与凭据安全。\n'
        '- L2：跨文件或核心业务逻辑/状态机/错误处理重写、配置 Schema 或模块契约变更、运维/CI/Hook 门禁。\n'
        '- L1：常规孤立单文件生产代码改写（有新增生产代码且无并发/跨文件契约风险）、单测改动、规范/Skill 文档。\n'
        '- L0：仅普通非规范文档小改（如 README）、纯删除 0-caller 死代码且无副作用（无新增生产代码）、或纯注释微调。\n\n'
        f'变更统计：{stats}\n'
        f'diff 是否截断：{str(truncated).lower()}\n\n'
        f'diff：\n{text(diff_bytes)}\n')

def _call_triage_api(base_url, token, model, prompt, timeout):
    body_in = json.dumps({'model': model, 'max_tokens': 2048, 'messages': [{'role': 'user', 'content': prompt}]})
    request = urllib.request.Request(
        base_url.rstrip('/') + '/v1/messages', data=body_in.encode('utf-8'), method='POST',
        headers={'Content-Type': 'application/json', 'x-api-key': token, 'anthropic-version': '2023-06-01'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status, body = getattr(response, 'status', 200), response.read()
    if status != 200:
        raise RuntimeError(f'HTTP {status}')
    return json.loads(body.decode('utf-8'))

def _extract_triage_json(payload):
    blocks = payload.get('content') if isinstance(payload, dict) else None
    if not isinstance(blocks, list):
        raise ValueError('missing content list')
    raw = ''.join(str(b.get('text', '')) for b in blocks if isinstance(b, dict) and b.get('type') == 'text').strip()
    if not raw:
        raise ValueError('no text block in response')
    lines = raw.splitlines()
    if lines and lines[0].strip().startswith('```'):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith('```'):
        lines = lines[:-1]
    data = json.loads('\n'.join(lines).strip())
    if not isinstance(data, dict):
        raise ValueError('triage JSON is not an object')
    level, triggers, reason = data.get('level'), data.get('triggers'), data.get('reason')
    if level not in ('L0', 'L1', 'L2', 'L3'):
        raise ValueError(f'invalid triage level: {level!r}')
    if not isinstance(triggers, list) or not isinstance(reason, str):
        raise ValueError('triage triggers must be a list and reason a string')
    return level, [str(item) for item in triggers], reason

def _triage_once(base_url, token, model, prompt, timeout):
    try:
        payload = _call_triage_api(base_url, token, model, prompt, timeout)
        level, triggers, reason = _extract_triage_json(payload)
        return {'level': level, 'triggers': triggers, 'reason': reason}
    except Exception as exc:
        return {'level': None, 'error': f'{type(exc).__name__}: {exc}'}

def run_dpsk_triage(repo, base, head, rows, floor, args):
    result = {'called': False, 'dpsk_votes': [], 'dpsk_level': None, 'dpsk_triggers': [],
              'dpsk_reason': 'skipped', 'diff_truncated': False, 'triage_fallback': False,
              'truncated_floor': None, 'fallback_floor': None}
    code_floor = floor.get('level')
    skip_reason = ('no_code_diff' if code_floor == 'no_code_diff' else
                   'code_floor L3' if code_floor == 'L3' else
                   '--no-triage' if getattr(args, 'no_triage', False) else None)
    if skip_reason:
        result['dpsk_reason'] = 'skipped: ' + skip_reason
        return result
    result['called'] = True
    ways = 1 if (classify_rows(rows)['doc_only'] and not floor.get('has_norm_doc')) else 3
    try:
        triage_diff, truncated = _triage_diff(repo, base, head, rows)
        diff_error = None
    except Exception as exc:
        triage_diff, truncated, diff_error = b'', False, f'{type(exc).__name__}: {exc}'
    result['diff_truncated'] = truncated
    if truncated:
        result['truncated_floor'] = 'L2'
    try:
        if diff_error:
            raise ValueError(diff_error)
        base_url, token, model = _triage_channel(args)
        if not base_url or not token or not model:
            raise ValueError('triage channel incomplete (need base_url, token, model)')
        prompt, timeout = _triage_prompt(triage_diff, rows, truncated), getattr(args, 'triage_timeout', 25.0)
        call = lambda _: _triage_once(base_url, token, model, prompt, timeout)
        if ways == 1:
            votes = [call(0)]
        else:
            with ThreadPoolExecutor(max_workers=3) as pool:
                votes = list(pool.map(call, range(ways)))
    except Exception as exc:
        votes = [{'level': None, 'error': f'{type(exc).__name__}: {exc}'} for _ in range(ways)]
    result['dpsk_votes'] = votes
    successes = [vote for vote in votes if vote.get('level')]
    if successes:
        levels = [vote['level'] for vote in successes]
        winner = next(vote for vote in successes if vote['level'] == max_level(*levels))
        reason = winner.get('reason', '')
        if len(set(levels)) > 1:
            reason = f'votes={levels}; {reason}'
        result.update(dpsk_level=winner['level'], dpsk_triggers=winner.get('triggers', []), dpsk_reason=reason)
    else:
        errors = list(dict.fromkeys(vote.get('error', 'unknown error') for vote in votes))
        result.update(triage_fallback=True, dpsk_level=None, dpsk_triggers=[],
                      dpsk_reason='triage_fallback: ' + '; '.join(errors),
                      fallback_floor='L1' if floor.get('is_low_risk_fallback_eligible') else 'L2')
    return result

def resolve_disagreement_log(args):
    def pick(value):
        value = str(value).strip()
        return None if value.lower() in DISABLED_LOG_VALUES else Path(value).expanduser()
    for raw in (getattr(args, 'disagreement_log', None),
                os.environ.get('ORCA_TRIAGE_DISAGREEMENT_LOG'), _CFG.get('disagreement_log')):
        if raw is not None:
            return pick(raw)
    return Path.home() / '.orca' / 'state' / 'triage_disagreements.jsonl'

def _append_disagreement(log_path, record):
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    except OSError:
        pass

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
        rows.append({'path': path, 'old_path': old if path != old else None, 'status': status, 'kind': kind})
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
    stats = {k: sum(r['kind'] == k for r in rows) for k in ('added', 'modified', 'renamed', 'deleted')}
    stats.update(files=len(rows), added_lines=adds, deleted_lines=deletes,
                 changed_lines=adds + deletes, net_lines=adds - deletes)
    return rows, stats

def _matcher_name_hit(name, matcher):
    if any(part in name for part in matcher.get('substrings') or ()):
        return True
    tokens = {token for token in re.split(r'[^a-z0-9]+', name) if token}
    return any(token in tokens for token in matcher.get('tokens') or ())

def detect_profile(repo, matchers=None, sections=None):
    matchers = _sanitize_profile_matchers(PROFILE_MATCHERS if matchers is None else matchers)
    sections = _sanitize_profile_sections(PROFILE_SECTIONS if sections is None else sections)
    repo = Path(repo)
    names = [repo.name.lower()] + ([repo.parent.name.lower()] if repo.parent and repo.parent.name else [])
    for name in names:
        for matcher in matchers:
            if matcher.get('profile') in sections and _matcher_name_hit(name, matcher):
                return matcher['profile']
    return 'none'

def _parse_anchors(content, requested):
    errors, positions = [], {}
    for name in requested:
        starts = list(re.finditer(r'<!--\s*review:' + re.escape(name) + r':start\s*-->', content))
        ends = list(re.finditer(r'<!--\s*review:' + re.escape(name) + r':end\s*-->', content))
        if not starts and not ends:
            errors.append(f'missing anchor: {name}')
        elif len(starts) != 1 or len(ends) != 1:
            kind = 'duplicate' if len(starts) > 1 or len(ends) > 1 else 'incomplete'
            errors.append(f'{kind} anchor: {name} (start={len(starts)}, end={len(ends)})')
        elif starts[0].end() > ends[0].start():
            errors.append(f'out-of-order anchor: {name}')
        else:
            positions[name] = (starts[0].end(), ends[0].start())
    ordered = sorted(positions, key=lambda key: positions[key][0])
    bad = set()
    for index, left in enumerate(ordered):
        for right in ordered[index + 1:]:
            if positions[left][1] > positions[right][0]:
                errors.append(f'overlapping anchor pair: {left}, {right}')
                bad.update((left, right))
    for name in bad:
        positions.pop(name, None)
    return positions, errors

def load_protocol(role, path):
    info = {'path': str(path), 'sha256': None, 'anchors_loaded': [], 'missing_anchors': [],
            'degraded': False, 'errors': [], 'sections': {}}
    if role == 'none':
        return info
    requested = ANCHOR_ORDER.get(role, ())
    try:
        raw = path.read_bytes(); content = raw.decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        info.update(degraded=True, missing_anchors=list(requested),
                    errors=[f'protocol file unreadable: {path} ({type(exc).__name__})'])
        return info
    info['sha256'] = hashlib.sha256(raw).hexdigest()[:8]
    positions, errors = _parse_anchors(content, requested)
    for name in requested:
        if name in positions:
            info['sections'][name] = content[positions[name][0]:positions[name][1]]
            info['anchors_loaded'].append(name)
    info['missing_anchors'] = [name for name in requested if name not in info['sections']]
    info.update(errors=errors, degraded=bool(info['missing_anchors'] or errors))
    return info

def load_reality_profile(profile_path, role, profile, repo, sections=None, matchers=None):
    path = Path(profile_path)
    info = {'path': str(path), 'profile': 'none', 'matched': False, 'sha256': None,
            'section_sha256': None, 'degraded': False, 'errors': [], 'section': None}
    if role not in ('a4', 'single'):
        return info
    resolved_sections = _sanitize_profile_sections(PROFILE_SECTIONS if sections is None else sections)
    resolved = detect_profile(repo, matchers=matchers, sections=resolved_sections) if profile == 'auto' else profile
    info['profile'] = resolved
    if resolved == 'none':
        return info
    heading = resolved_sections.get(resolved)
    if not heading:
        info.update(degraded=True, errors=[f'unknown profile section mapping: {resolved}'])
        return info
    try:
        raw = path.read_bytes(); content = raw.decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        info.update(degraded=True, errors=[f'reality profile unreadable: {path} ({type(exc).__name__})'])
        return info
    info['sha256'] = hashlib.sha256(raw).hexdigest()[:8]
    match = re.search(r'(?m)^' + re.escape(heading), content)
    if not match:
        info.update(degraded=True, errors=[f'reality profile section heading missing: {heading} in {path}'])
        return info
    next_match = re.search(r'(?m)^## ', content[match.end():])
    section = content[match.start():match.end() + next_match.start() if next_match else len(content)]
    if not section.strip():
        info.update(degraded=True, errors=[f'reality profile section empty: {heading} in {path}'])
        return info
    info.update(section=section, matched=True, section_sha256=hashlib.sha256(section.encode('utf-8')).hexdigest()[:8])
    return info

def snapshot(repo, head, dest):
    """Materialize exact tracked regular blobs, never checkout or execute target code."""
    entries, unsupported = [], []
    for record in filter(None, git(repo, 'ls-tree', '-rz', '--full-tree', head).split(b'\0')):
        meta, path = record.split(b'\t', 1)
        mode, kind, sha = meta.split()
        if kind != b'blob' or mode == b'120000':
            unsupported.append(text(path)); continue
        entries.append((mode, sha, text(path)))
    batch = subprocess.run(['git', '-C', str(repo), 'cat-file', '--batch'],
                           input=b''.join(sha + b'\n' for _, sha, _ in entries),
                           capture_output=True, timeout=120, check=True, cwd=dest)
    data, pos = batch.stdout, 0
    for mode, _, name in entries:
        end = data.index(b'\n', pos)
        size = int(data[pos:end].split()[-1]); pos = end + 1
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data[pos:pos + size]); pos += size + 1
        path.chmod(int(mode, 8) & 0o777)
    return unsupported

def architecture(source, rows):
    paths = {'AGENTS.md' if (source / 'AGENTS.md').is_file() else 'CLAUDE.md'}
    for row in rows:
        for name in (row['path'], row['old_path']):
            parent = Path(name).parent if name else Path('.')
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
            dirs.update(ancestor / name for name in ('utils', 'common') if (source / ancestor / name).is_dir())
    if dirs:  # Also discover shared utilities elsewhere in the tracked repository tree.
        dirs.update(p.relative_to(source) for p in source.rglob('*') if p.is_dir() and p.name in ('utils', 'common'))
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
            output = re.sub(r' \| elapsed=\d+ms', '', output.replace(str(source), 'HEAD'))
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
        command = [STATIC_PYTHON, '-I', '-B', script, '--repo', repo, '--base', base, '--head', head, '--source-root', '.', *args]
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
    return value if len(data) <= limit else data[:limit].decode('utf-8', 'ignore')

def _cap_text_with_pointer(value, pointer, limit):
    if _utf8_len(value) <= limit:
        return value
    return (_utf8_prefix(pointer, limit) if _utf8_len(pointer) >= limit
            else _utf8_prefix(value, limit - _utf8_len(pointer)) + pointer)

def _core_header(manifest, out):
    manifest_path = out / 'manifest.json'
    gate_reason = _cap_text_with_pointer(str(manifest['gate_reason']), f' … [截断；完整信息：{manifest_path}]', GATE_REASON_LIMIT)
    static_display = _cap_text_with_pointer(
        json.dumps(manifest['static_review'], ensure_ascii=False), f' [截断；完整信息：{manifest_path}]', STATIC_RENDER_LIMIT)
    lines = [
        '# A0 Review Pack',
        f"本次验证范围：{manifest['mode']} BASE..HEAD；整 MR 语义基准 SHA：{manifest['base_sha']}",
        f"- BASE: {manifest['base_sha']}", f"- HEAD: {manifest['head_sha']}",
        f"- merge-base: {manifest['merge_base']}", f"- Gate: **{manifest['gate']}** — {gate_reason}",
        f"- Level: **{manifest['level']}**（seat: {manifest['seat_plan']}；code_floor={manifest['code_floor']}, "
        f"keyword={manifest['keyword_level']}, dpsk_level={manifest['dpsk_level'] or 'skipped'}, "
        f"fallback={manifest['triage_fallback']}, disagreement={manifest['disagreement']}）", '',
        f"- Role: {manifest['role']}",
    ]
    protocol, reality, role = manifest.get('protocol') or {}, manifest.get('reality_profile') or {}, manifest['role']
    if role != 'none':
        lines.append(f"- Protocol: {protocol.get('path', '')} sha256={protocol.get('sha256') or 'unavailable'} "
                     f"degraded={'yes' if protocol.get('degraded') else 'no'}")
    else:
        lines.append('- Protocol: (not requested; role=none)')
    if role == 'a3':
        lines.append('- 线上画像提示：依赖线上拓扑/概率的发现标 `PLAUSIBLE` 交 A4 对照 `production-reality-profile.md` 核对，A3 不必全量读取画像。')
    elif role in ('a4', 'single'):
        profile = manifest.get('profile') or 'none'
        lines.append('- Profile: none' if profile == 'none' else
                     f"- Profile: {profile} sha256={reality.get('sha256') or 'unavailable'} "
                     f"section_sha256={reality.get('section_sha256') or 'unavailable'} "
                     f"degraded={'yes' if reality.get('degraded') else 'no'}")
    lines.append(f"- Static: {static_display}")
    lines.append('- 恢复建议：空 diff 请重新选择 BASE/HEAD；冲突请先解决并提交；static exit 2 请修复身份/契约后重采。')
    lines.append('- 未验证边界：静态拓扑不是调用绑定证明；未运行目标代码/CI，不代替 A3/A4 语义审查。')
    lines.append(f"- 完整产物：{out / 'manifest.json'}；{out / 'diff.patch'}；{out / 'architecture.md'}；"
                 f"{out / 'topology.md'}；{out / 'neighborhood.md'}")
    return '\n'.join(lines) + '\n'

def _gate0_block(manifest, protocol):
    role = manifest['role']
    if role == 'none':
        return ''
    info = protocol or {}
    section = (info.get('sections') or {}).get('gate0')
    if section:
        return '\n' + section.strip() + '\n'
    if isinstance(protocol, dict):
        protocol['degraded'] = True
    meta = manifest.get('protocol')
    if isinstance(meta, dict):
        meta['degraded'] = True
        errors = meta.setdefault('errors', [])
        if 'missing anchor: gate0' not in errors:
            errors.append('missing anchor: gate0')
    path = info.get('path') or ''
    return f"\n## 〇、方案合理性前置闸门（Gate 0）\n> [协议原文缺失：锚点 gate0；原文文件：{path}]\n"

def _protocol_block(manifest, protocol):
    role = manifest['role']
    if role == 'none':
        return ''
    info = protocol or {}
    sections = info.get('sections') or {}
    requested = ANCHOR_ORDER.get(role, ())
    path, sha = info.get('path') or '', info.get('sha256') or 'unavailable'
    parts = [f"\n## Protocol Sections（role={role}；锚点原文 100% 内联；sha256={sha}）\n"]
    if info.get('degraded'):
        problems = '; '.join(info.get('errors') or []) or ('missing anchors: ' + ', '.join(requested))
        parts.append(f"\n> [降级提示] 协议原文提取不完整：{problems}；原文文件：{path}\n")
    for name in requested:
        if name == 'gate0':
            continue
        parts.append(sections.get(name, f"\n[协议原文缺失：锚点 {name}；原文文件：{path}]\n"))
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
        return f"\n## Single-repo Reality Profile（{profile_name}；降级）\n> [降级提示] 单仓线上画像提取失败：{problems}；原文文件：{path}\n"
    section = info.get('section')
    if not section:
        return f"\n## Single-repo Reality Profile（{profile_name}；降级）\n> [降级提示] 单仓线上画像内容为空；原文文件：{path}\n"
    sha, section_sha = info.get('sha256') or 'unavailable', info.get('section_sha256') or 'unavailable'
    return f"\n## Single-repo Reality Profile（{profile_name}；sha256={sha}；section_sha256={section_sha}）\n{section}\n"

def _files_block(manifest, out):
    files = '\n'.join(f"- {r['status']} {r['path']}" for r in manifest['changed_files'])
    return f"\n## Changed files\n{files}\n完整清单：{out / 'manifest.json'}\n"

def _cap_section(title, content, artifact, limit):
    full = f"\n## {title}\n{content}\n"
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
    gate0_block = _gate0_block(manifest, protocol)
    protocol_block = _protocol_block(manifest, protocol)
    profile_block = _profile_block(manifest, profile)
    arch_block = _cap_section('[always:arch]', arch, out / 'architecture.md', ARCH_RENDER_LIMIT)[0] if arch else ''
    guaranteed = core + gate0_block + protocol_block + profile_block + arch_block + _files_block(manifest, out)
    if _utf8_len(guaranteed) > PACK_LIMIT:
        guaranteed += '\n> [预算提示] 保底原文超 32KiB 目标预算；已保留全部保底原文，较长弹性节折叠为指针。\n'
    remaining = PACK_LIMIT - _utf8_len(guaranteed)
    sections = ([('邻域拓扑', topo, 'topology.md', TOPO_RENDER_LIMIT, True)] if topo else []) + (
        [('新增/改名邻域 3 问目录证据', neighbors, 'neighborhood.md', NEIGHBORS_RENDER_LIMIT, False)] if neighbors else [])
    if not sections:
        return guaranteed
    options = []
    for title, content, artifact, limit, is_topo in sections:
        full_text, retained = _cap_section(title, content, out / artifact, limit)
        folded_text = f'\n## {title}\n[预算折叠；完整原文：{out / artifact}]\n'
        opts = [(full_text, retained, True)]
        if _utf8_len(folded_text) < _utf8_len(full_text):
            opts.append((folded_text, 0, False))
        options.append((is_topo, opts))
    combos = [('', 0, False)]
    for is_topo, opts in options:
        combos = [(text_so_far + opt_text, retained_so_far + opt_retained, topo_full or (is_topo and opt_full))
                  for text_so_far, retained_so_far, topo_full in combos for opt_text, opt_retained, opt_full in opts]
    feasible = [combo for combo in combos if _utf8_len(combo[0]) <= remaining]
    chosen = (max(feasible, key=lambda combo: (combo[1], 1 if combo[2] else 0)) if feasible else
              min(combos, key=lambda combo: (_utf8_len(combo[0]), -combo[1], 0 if combo[2] else 1)))
    return guaranteed + chosen[0]

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--base', required=True)
    parser.add_argument('--head', default='HEAD')
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--mode', choices=['full', 'incremental'], default='full')
    parser.add_argument('--skip-static', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--level', choices=['auto', 'L0', 'L1', 'L2', 'L3'], default='auto')
    parser.add_argument('--min-level', choices=['L0', 'L1', 'L2', 'L3'], default=None)
    parser.add_argument('--no-triage', action='store_true')
    parser.add_argument('--triage-timeout', type=float, default=25.0)
    parser.add_argument('--triage-model', default=None)
    parser.add_argument('--disagreement-log', type=Path, default=None)
    parser.add_argument('--role', choices=['none', 'single', 'a3', 'a4'], default='none')
    parser.add_argument('--profile', default='auto', help='Profile name from local-profile.json, auto, or none')
    parser.add_argument('--protocol-file', type=Path, default=None, help='Override code-review-protocol.md path')
    parser.add_argument('--profile-file', type=Path, default=None, help='Override production-reality-profile.md path')
    parser.add_argument('--repomap', type=Path, default=None, help='Override repomap.py path')
    parser.add_argument('--static-python', type=Path, default=None, help='Override analysis Python path')
    parser.add_argument('--static-root', type=Path, default=None, help='Override static-review skill root')
    args = parser.parse_args(argv)
    if args.profile not in ('auto', 'none') and args.profile not in PROFILE_SECTIONS:
        available = ', '.join(sorted(PROFILE_SECTIONS)) or '(none configured)'
        parser.error(f"invalid --profile {args.profile!r}; choose auto, none, or one of: {available}; "
                     "configure profile_sections in local-profile.json")
    global REPOMAP, STATIC_PYTHON, STATIC_ROOT, PROTOCOL_FILE, REALITY_PROFILE_FILE
    for attr, name in (('repomap', 'REPOMAP'), ('static_python', 'STATIC_PYTHON'), ('static_root', 'STATIC_ROOT'),
                       ('protocol_file', 'PROTOCOL_FILE'), ('profile_file', 'REALITY_PROFILE_FILE')):
        if getattr(args, attr) is not None:
            globals()[name] = getattr(args, attr).expanduser()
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
        patch = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--binary', '-M',
                    '--src-prefix=a/', '--dst-prefix=b/', base, head, '--')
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
        floor = compute_code_floor(rows, stats, args.mode)
        code_floor = floor['level']
        keyword_level, keyword_hits = scan_keyword_level(patch, rows)
        if gate == 'PASS':
            triage = run_dpsk_triage(repo, base, head, rows, floor, args)
        else:
            triage = {'called': False, 'dpsk_votes': [], 'dpsk_level': None, 'dpsk_triggers': [],
                      'dpsk_reason': f'skipped: gate {gate}', 'diff_truncated': False,
                      'triage_fallback': False, 'truncated_floor': None, 'fallback_floor': None}
        min_level = max_level(args.min_level, None if args.level == 'auto' else args.level)
        skip_llm_review = code_floor == 'no_code_diff'
        final_level = 'no_code_diff' if skip_llm_review else max_level(
            code_floor, keyword_level, triage['dpsk_level'], triage['fallback_floor'], triage['truncated_floor'], min_level)
        vote_levels = {vote['level'] for vote in triage['dpsk_votes'] if vote.get('level')}
        disagreement = bool(gate == 'PASS' and (
            (triage['dpsk_level'] is not None and keyword_level != triage['dpsk_level']) or len(vote_levels) > 1))
        log_path = resolve_disagreement_log(args)
        if gate == 'PASS' and disagreement and log_path is not None:
            resolved_log = log_path.expanduser().resolve()
            if not (resolved_log == root or root in resolved_log.parents):
                _append_disagreement(resolved_log, {
                    'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'repo': str(repo), 'base': base, 'head': head, 'code_floor': code_floor,
                    'keyword_level': keyword_level, 'keyword_hits': keyword_hits,
                    'dpsk_level': triage['dpsk_level'], 'dpsk_triggers': triage['dpsk_triggers'],
                    'dpsk_reason': triage['dpsk_reason'], 'dpsk_votes': triage['dpsk_votes'],
                    'final_level': final_level, 'files': [row['path'] for row in rows][:50]})
        level_reasons = list(floor['reasons'])
        level_reasons.append(f"keyword={keyword_level}" + (f": {', '.join(keyword_hits)}" if keyword_hits else ''))
        level_reasons.append(f"triage={triage['dpsk_level'] or ('fallback' if triage['triage_fallback'] else 'skipped')}: {triage['dpsk_reason']}")
        if triage['diff_truncated']:
            level_reasons.append('triage diff truncated at 24000 bytes -> L2 floor')
        if min_level:
            level_reasons.append(f'min_level={min_level}')
        if disagreement:
            level_reasons.append(f"disagreement: keyword={keyword_level} vs triage={triage['dpsk_level']}")
        level_reasons.append(f'final={final_level}')
        protocol_full = load_protocol(args.role, PROTOCOL_FILE)
        profile_full = load_reality_profile(REALITY_PROFILE_FILE, args.role, args.profile, repo)
        manifest = {
            'base_sha': base, 'head_sha': head, 'merge_base': merge, 'mode': args.mode,
            'gate': gate, 'gate_reason': reason,
            'level': final_level, 'effective_level': final_level, 'skip_llm_review': skip_llm_review,
            'code_floor': code_floor, 'keyword_level': keyword_level, 'keyword_hits': keyword_hits,
            'dpsk_level': triage['dpsk_level'], 'dpsk_triggers': triage['dpsk_triggers'],
            'dpsk_reason': triage['dpsk_reason'], 'dpsk_votes': triage['dpsk_votes'],
            'diff_truncated': triage['diff_truncated'], 'triage_fallback': triage['triage_fallback'],
            'disagreement': disagreement, 'min_level': min_level,
            'seat_plan': SEAT_PLAN.get(final_level, ''), 'level_reasons': level_reasons,
            'role': args.role, 'profile': profile_full.get('profile', 'none'),
            'prod_files_count': cls['prod_files_count'], 'prod_added': cls['prod_added'],
            'prod_deleted': cls['prod_deleted'], 'test_files_count': cls['test_files_count'],
            'doc_files_count': cls['doc_files_count'], 'test_only': cls['test_only'],
            'doc_only': cls['doc_only'], 'pure_delete': cls['pure_delete'],
            'stats': stats, 'changed_files': rows, 'static_review': static,
            'protocol': {k: v for k, v in protocol_full.items() if k != 'sections'},
            'reality_profile': {k: profile_full.get(k) for k in ('path', 'sha256', 'section_sha256')}
                               | {k: profile_full.get(k, default) for k, default in
                                  (('matched', False), ('degraded', False), ('errors', []))},
            'artifacts': {n: str(out / n) for n in ('manifest.json', 'review-pack.md', 'diff.patch',
                                                 'architecture.md', 'topology.md', 'neighborhood.md')},
        }
        pack_text = render_pack(manifest, out, arch, topo, neighbors, protocol_full, profile_full)
        (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (out / 'review-pack.md').write_text(pack_text, encoding='utf-8')
        print(json.dumps(manifest, ensure_ascii=False) if args.json else f'{gate}: {out / "review-pack.md"}')
        return 0 if gate == 'PASS' else 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
