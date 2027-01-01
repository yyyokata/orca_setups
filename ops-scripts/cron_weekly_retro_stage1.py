#!/usr/bin/env python3
"""Weekly retro Stage 1: read-only 4-section aggregation, deterministic <=14KB pack, safe deliver."""
import argparse, contextlib, datetime as dt, glob, hashlib, json, os, pathlib, re, shutil, sqlite3, subprocess, sys, tempfile, time
CST = dt.timezone(dt.timedelta(hours=8))
DEFAULT_CONFIG_PATH = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'weekly_retro_config.json'))
DEFAULT_LIVE_DIR = os.path.expanduser('~/.orca/bots/bot/patrol/packs')
DEFAULT_OUT_DIR = os.path.join(os.environ.get("ORCA_WORKSPACE_TMP_ROOT") or "~/Workspace/.tmp", "artifacts", "weekly-retro-dryrun")
SECTIONS = ('review', 'rework', 'profile', 'assets')
TITLES = {'review': '## 一、Review 质量与 P 级定级校准（review）', 'rework': '## 二、高频返工根因聚类（rework）', 'profile': '## 三、线上实际情况画像保鲜（profile）', 'assets': '## 四、四处资产周级回头精简（assets）'}
REVIEW_SKIP_LINE, SECTION_SKIP_LINE = '已按配置/Week-0 口径跳过（原因：本周已完成 Review 回溯）', '已按配置跳过（--skip-sections）'
DEFAULT_CONFIG = {
    'window_days': 7, 'max_pack_bytes': 14000, 'skip_sections': [], 'skip_project_a': True,
    'skip_project_a_reason': '大重构（#28–#31）完成前暂跳过精简', 'keep_archive_weeks': 12,
    'paths': {'project_a_repo': '~/Workspace/project_a/project_a', 'skills_repo': '~/Workspace/skills/shared-skills',
              'skills_workspace_root': '~/Workspace/shared-skills', 'orca_setups_repo': '~/Workspace/environment/orca_setups',
              'performance_root': '~/Workspace/performance', 'profile_doc': '~/.orca/bots/shared-rules/production-reality-profile.md'},
}
BOTS = ('bot', 'bot-2', 'bot-3', 'bot-4', 'bot-5')
ORCA_CALLER_IDENTITY_ENV_KEYS = frozenset({'ORCA_AGENT_SESSION_ID', 'ORCA_SESSION_ID', 'ORCA_TERMINAL_HANDLE', 'ORCA_AGENT_PANE', 'ORCA_PANE_KEY', 'ORCA_AGENT_LAUNCH', 'ORCA_AGENT_LAUNCH_TOKEN', 'ORCA_AGENT_SESSION_TOOL_TOKEN', 'ORCA_SHARED_TOOL_PROCESS_PROVIDER', 'HERMES_SESSION_ID', 'HERMES_SESSION_CHAT_ID', 'ORCA_STRUCTURED_SESSION', 'ORCA_BOT_TOOLS_TOKEN', 'ORCA_CHAT_SCRATCH_DIR', 'CLAUDECODE'})
ORCA_CALLER_IDENTITY_ENV_PREFIXES = ('CLAUDE_CODE_',)
BACKGROUND_SENDER = 'orca:background-tasks'
SILENT_TAIL = '\n\n---\n> [系统投递：本回顾已由后台独立出稿；接收新对话首轮仅输出 NO_REPLY 静默呈现，Owner 后续追问、讨论或拍板时全工具正常响应。]'
BUCKETS = (('需求/范围漂移或膨胀', r'需求(?:变更|漂移|膨胀)|扩范围|范围(?:漂移|膨胀|变更)|scope\s*(?:creep|bloat)|bloat|REJECT_BLOAT'), ('静态/规范/单测门禁漏检', r'规范|lint|ruff|格式|静态|单测|测试|test|pyrefly|门禁|漏检|断言|类型'), ('环境/CI/构建差异', r'\bCI\b|构建|编译|镜像|依赖|环境|flaky|超时|timeout|pipeline|流水线|容器'), ('状态机/并发/边界缺陷', r'状态机|并发|边界|竞态|race|锁|死锁|生命周期|空指针|null|异常|崩溃|越界|线程|回调|重入'))
CAPS = ((8, 120), (5, 120), (3, 120), (3, 80), (2, 60), (1, 40), (0, 0))
def fail(warnings, msg, ret=None): return warnings.append(msg) or ret
def attempt(fn, default=None):
    try: return fn()
    except Exception: return default
def to_int(v, d=0): return attempt(lambda: int(v), d)
def clip(text, n): return '' if n <= 0 else (s if len(s := re.sub(r'\s+', ' ', str(text or '')).strip()) <= n else s[:n - 1].rstrip() + '…')
def parse_ts(v):
    if isinstance(v, (int, float)): return float(v)
    if not isinstance(v, str) or not v.strip(): return None
    iso = attempt(lambda: dt.datetime.fromisoformat(v.strip().replace('Z', '+00:00')))
    return (iso.replace(tzinfo=CST) if iso.tzinfo is None else iso).timestamp() if iso is not None else attempt(lambda: float(v))
def git_time(ts): return dt.datetime.fromtimestamp(ts, CST).isoformat()
def has_escalate(text):
    ms, s = list(re.finditer(r'ESCALATE_TO_L2', str(text or ''), re.I)), str(text or '')
    return any(not re.search(r'(?:无需|不需|无|未|不|非|没有|免|not|no)\s*(?:额外|任何|新增|触发|需要|需|做|执行|发起|升级|进入)?\s*$', s[max(0, m.start() - 16):m.start()], re.I) and not re.match(r'\s*(?:[:=：]|为|is)?\s*(?:false|0|否|no)\b', s[m.end():m.end() + 16], re.I) for m in ms)
def repo_name(key):
    return os.path.basename(b[:-4].rstrip('/') if (b := str(key).split('|', 1)[0].rstrip('/')).endswith('.git') else b) or b
def event_text(kind, obj):
    if not isinstance(obj, dict) or kind not in ('commented', 'edited', 'made'): return ''
    fields = obj.get('fields') if kind == 'edited' and isinstance(obj.get('fields'), dict) else {}
    def val(v): return (val(v['to']) if 'to' in v else ' '.join(val(x) for x in v.values())) if isinstance(v, dict) else (' '.join(val(x) for x in v) if isinstance(v, list) else (str(v) if isinstance(v, (str, int, float)) and str(v) else ''))
    parts = [val(v) for v in fields.values()] + [val(obj.get(k)) for k in ('text', 'title', 'description', 'doneMeans')]
    return ' '.join(x for x in dict.fromkeys(parts) if x)
def load_json(path): return json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
def read_text(path, limit=None):
    with open(path, 'r', encoding='utf-8', errors='replace') as fh: return fh.read(limit) if limit else fh.read()
def read_json(path, warnings, label):
    return val if (val := attempt(lambda: load_json(path))) is not None else fail(warnings, ('missing:' if not os.path.isfile(path) else 'error:') + label)
def query_rows(db, sql, params, warnings, label):
    if not os.path.isfile(db): return fail(warnings, f'missing:{label}', [])
    try:
        with contextlib.closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=2.0)) as con:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql, params)]
    except Exception as exc: return fail(warnings, f'error:{label}:{type(exc).__name__}', [])
def run_cmd(cmd, timeout=15, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout or '', p.stderr or ''
    except Exception as exc: return -1, '', str(exc)
def file_stats(path):
    if (data := attempt(lambda: pathlib.Path(path).read_bytes())) is None: return None
    return {'bytes': len(data), 'lines': 0 if b'\x00' in data[:4096] else data.count(b'\n') + (1 if data and not data.endswith(b'\n') else 0), 'binary': b'\x00' in data[:4096], 'sha1': hashlib.sha1(data).hexdigest()}
def git_numstat(repo, start_ts, end_ts):
    rc, out, _ = run_cmd(['git', '-C', repo, 'log', f'--since={git_time(start_ts)}', f'--until={git_time(end_ts - 1)}', '--numstat', '--format='], env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))
    if rc != 0: return None
    pairs = [(int(p[0]), int(p[1])) for p in (l.split('\t') for l in out.splitlines()) if len(p) == 3 and p[0].isdigit() and p[1].isdigit()]
    return sum(p[0] for p in pairs), sum(p[1] for p in pairs)
def iter_files(root, exts=None, skip_dirs=(), skip_prefix=(), skip_dir_prefix=()):
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not d.startswith('.') and not d.startswith(skip_dir_prefix))
        yield from (os.path.join(dirpath, n) for n in sorted(names) if (exts is None or n.endswith(exts)) and not n.startswith(skip_prefix))
def tree_stats(root, **kw):
    items = [{'path': os.path.relpath(p, root), 'lines': stt['lines'], 'bytes': stt['bytes'], 'mtime': os.path.getmtime(p)} for p in (iter_files(root, **kw) if os.path.isdir(root) else []) if os.path.isfile(p) and not os.path.islink(p) and (stt := file_stats(p)) is not None]
    return {'files': len(items), 'lines': sum(x['lines'] for x in items), 'bytes': sum(x['bytes'] for x in items), 'items': items}
def git_stats(repo, warnings, label, start_ts, end_ts):
    if not os.path.isdir(repo): return fail(warnings, f'missing:{label}')
    rc, out, _ = run_cmd(['git', '-C', repo, 'ls-files', '-z'], env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))
    if rc != 0: return fail(warnings, f'error:{label}_git')
    stats = [{'path': rel, **st} for rel in out.split('\0') if rel and (st := file_stats(os.path.join(repo, rel))) is not None]
    added, deleted = git_numstat(repo, start_ts, end_ts) or fail(warnings, f'error:{label}_git_log', (0, 0))
    by_hash = {}
    for s in stats:
        if not s['binary'] and s['bytes']: by_hash.setdefault(s['sha1'], []).append(s['path'])
    dups = sorted([sorted(v) for v in by_hash.values() if len(v) > 1], key=lambda g: (-len(g), g[0]))
    rc3, out3, _ = run_cmd(['git', '-C', repo, 'log', f'--since={git_time(end_ts - 14 * 86400)}', f'--until={git_time(end_ts - 1)}', '--name-only', '--format='], env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))
    recent = {ln.strip() for ln in out3.splitlines() if ln.strip()} if rc3 == 0 else set()
    return {'files': len(stats), 'lines': sum(s['lines'] for s in stats), 'bytes': sum(s['bytes'] for s in stats), 'added_7d': added, 'deleted_7d': deleted, 'net_7d': added - deleted, 'top_files': sorted(stats, key=lambda s: (-s['lines'], -s['bytes'], s['path'])), 'duplicates': dups, 'dormant': sorted(s['path'] for s in stats if s['path'] not in recent)}
def load_config(path, warnings):
    cfg = {**DEFAULT_CONFIG, 'paths': dict(DEFAULT_CONFIG['paths']), 'skip_sections': list(DEFAULT_CONFIG['skip_sections'])}
    p = path or os.environ.get('WEEKLY_RETRO_CONFIG') or DEFAULT_CONFIG_PATH
    raw = attempt(lambda: load_json(p))
    if not isinstance(raw, dict): warnings.append(('config_missing:' if not os.path.isfile(p) else 'config_invalid:') + p)
    else: cfg.update({k: raw[k] for k in ('window_days', 'max_pack_bytes', 'skip_sections', 'skip_project_a', 'skip_project_a_reason', 'keep_archive_weeks') if k in raw})
    if isinstance(raw, dict) and isinstance(raw.get('paths'), dict): cfg['paths'].update(raw['paths'])
    return cfg, p
def resolve_paths(cfg):
    root = os.environ.get('WEEKLY_RETRO_ORCA_ROOT') or os.path.expanduser('~/.orca')
    paths = {'orca_root': root, 'bots_root': os.path.join(root, 'bots'), 'state_dir': os.path.join(root, 'state'), 'items_db': os.path.join(root, 'bot-items.sqlite'), 'work_db': os.path.join(root, 'bot-work.sqlite'), 'work_ledger_db': os.environ.get('WEEKLY_RETRO_WORK_LEDGER_DB') or os.environ.get('ORCA_WORK_LEDGER_DB') or os.path.join(root, 'state', 'work_ledger.sqlite'), 'claude_dir': os.environ.get('WEEKLY_RETRO_CLAUDE_DIR') or os.path.join(os.path.expanduser('~'), '.claude')}
    paths.update({k: os.environ.get('WEEKLY_RETRO_' + k.upper()) or cfg['paths'].get(k) or DEFAULT_CONFIG['paths'][k] for k in DEFAULT_CONFIG['paths']})
    paths['live_dir'] = os.environ.get('WEEKLY_RETRO_LIVE_DIR') or DEFAULT_LIVE_DIR
    paths['prev_snapshot'] = os.environ.get('WEEKLY_RETRO_PREV_SNAPSHOT') or os.path.join(paths['live_dir'], 'weekly_retro_snapshot.json')
    return paths
def load_items_ctx(paths, start_ts, end_ts, warnings):
    ctx = {'titles': {}, 'events': [], 'updates': [], 'dispatch_links': {}, 'comment_texts': {}}
    uid_map = {}
    for r in query_rows(paths['items_db'], 'SELECT uid,number,title,description,updated_at FROM items', (), warnings, 'bot_items'):
        num = uid_map[r['uid']] = to_int(r['number'])
        ctx['titles'][num] = r['title'] or ''
        if start_ts <= (uts := float(r['updated_at'] or 0) / 1000.0) < end_ts: ctx['updates'].append({'num': num, 'title': r['title'] or '', 'description': r['description'] or '', 'ts': uts})
    for r in query_rows(paths['items_db'], 'SELECT item_uid,kind,data,created_at FROM item_events WHERE created_at>=? ORDER BY created_at ASC', (int(start_ts * 1000),), [], 'bot_items_events'):
        ts, num = float(r['created_at']) / 1000.0, uid_map.get(r['item_uid'])
        if ts >= end_ts or not num: continue
        obj = o if isinstance(o := attempt(lambda: json.loads(r['data'] or '')), dict) else {}
        kind = r['kind'] or ''
        if kind == 'linked': ctx['dispatch_links'].setdefault(num, set()).update(lk for lk in (obj.get('links') or []) if isinstance(lk, str) and lk.startswith('dispatch:'))
        elif kind == 'commented' and re.search(r'R3|R4|R5|返工|打回|重审|rework', str(obj.get('text') or ''), re.I): ctx['comment_texts'].setdefault(num, []).append((ts, str(obj.get('text') or '')))
        ctx['events'].append({'num': num, 'kind': kind, 'ts': ts, 'data': obj})
    return ctx
def scan_threads(paths, warnings):
    out = {}
    packs = os.path.join(paths['bots_root'], 'bot', 'patrol', 'packs')
    if not os.path.isdir(packs): return fail(warnings, 'missing:patrol_packs', out)
    for f in sorted(glob.glob(os.path.join(packs, '*threads*.json'))):
        d = attempt(lambda: load_json(f))
        if not isinstance(d, dict):
            warnings.append('error:threads_parse')
            continue
        data = d.get('data') if isinstance(d.get('data'), dict) else {}
        mr = data.get('merge_request') if isinstance(data.get('merge_request'), dict) else {}
        threads = data.get('threads') if isinstance(data.get('threads'), list) else []
        if num := to_int(mr.get('Number')): out[num] = max(out.get(num, 0), sum(1 for t in threads if isinstance(t, dict) and str(t.get('Status', '')).lower() == 'open'))
    return out
def _wl_db_path(paths):
    return paths.get('work_ledger_db') or os.environ.get('ORCA_WORK_LEDGER_DB') or os.path.join(paths['state_dir'], 'work_ledger.sqlite')
def _wl_review_recs(paths, warnings):
    db = _wl_db_path(paths)
    rows = query_rows(db, "SELECT * FROM worker_runs WHERE review_level IS NOT NULL AND action IN ('A3','A4') ORDER BY started_at, id", (), warnings, 'work_ledger')
    issues = {r['id']: r for r in query_rows(db, 'SELECT id,title,owner_card_item_id FROM issues', (), [], 'work_ledger_issues')}
    mrs_by_issue = {}
    for r in query_rows(db, 'SELECT issue_id,mr_iid FROM issue_mrs', (), [], 'work_ledger_issue_mrs'):
        if to_int(r.get('mr_iid')): mrs_by_issue.setdefault(r.get('issue_id'), set()).add(to_int(r['mr_iid']))
    out = []
    for row in rows:
        ts = parse_ts(row.get('started_at'))
        if ts is None: continue
        raw_m = row.get('metrics_json') or '{}'
        m = attempt(lambda: json.loads(raw_m) if isinstance(raw_m, str) else {}, {})
        if not isinstance(m, dict): m = {}
        iss = issues.get(row.get('issue_id')) or {}
        nums = []
        if to_int(iss.get('owner_card_item_id')): nums.append(to_int(iss['owner_card_item_id']))
        blob = ' '.join([str(row.get('issue_id') or ''), str(iss.get('title') or ''), str(row.get('summary') or '')])
        for x in re.findall(r'(?:item[:_-]?|#)(\d+)', blob, re.I):
            if to_int(x) and to_int(x) not in nums: nums.append(to_int(x))
        lvl = str(row.get('review_level') or '').strip().upper()
        out.append({'row': row, 'metrics': m, 'ts': ts, 'items': sorted(nums), 'mrs': sorted(mrs_by_issue.get(row.get('issue_id')) or []),
                    'level': lvl if lvl in ('L1', 'L2', 'L3') else 'unknown', 'repo': str(m.get('repo') or ''), 'bundle_path': str(m.get('bundle_path') or '')})
    return out
def _run_verdict(rec):
    r, m = rec['row'], rec['metrics']
    verdict = str(r.get('verdict') or '')
    if verdict not in ('ok', 'blocked'): return None
    p0 = to_int(r.get('p0') if r.get('p0') is not None else m.get('p0'))
    p1 = to_int(r.get('p1') if r.get('p1') is not None else m.get('p1'))
    p2 = to_int(r.get('p2_count') if r.get('p2_count') is not None else m.get('p2_count'))
    blocking = bool(r.get('blocking')) if r.get('blocking') is not None else bool(m.get('blocking'))
    summary = str(r.get('summary') or m.get('summary') or '')
    return {'ts': rec['ts'], 'round': r.get('round_no') if r.get('round_no') is not None else m.get('round'), 'p0': p0, 'p1': p1, 'p2_count': p2,
            'blocking': blocking, 'summary': summary, 'escalate': has_escalate(summary), 'sha': str(r.get('head_sha') or m.get('head_sha') or ''),
            'items': rec['items'], 'mrs': rec['mrs'], 'level': rec['level'], 'repo': rec['repo'], 'bundle_path': rec['bundle_path']}
def collect_review(paths, start_ts, end_ts, items_ctx, warnings):
    ledger = query_rows(os.path.join(paths['state_dir'], 'mr_item_ledger.sqlite'), 'SELECT repo,iid,head_sha,state,title,approval,ci_summary,unresolved_threads,updated_at,last_synced_at,linked_item_ids FROM mrs', (), warnings, 'mr_item_ledger')
    watches = {}
    threads_open = scan_threads(paths, warnings)
    recs = _wl_review_recs(paths, warnings)
    def inwin(ts): return ts is not None and start_ts <= ts < end_ts
    dirs, rounds_by_item, n_disp = {}, {}, 0
    for rec in recs:
        ts = rec['ts']
        if not inwin(ts): continue
        n_disp += 1
        rid = str(rec['row'].get('id') or '')
        label = os.path.dirname(rec['bundle_path']) if rec['bundle_path'] else rid
        m = dirs.setdefault(rid, {'ts': ts, 'keys': set(), 'shas': [], 'round': rec['row'].get('round_no'), 'levels': set(), 'rec': rec, 'label': label})
        m['ts'] = max(m['ts'], ts)
        m['levels'].add(rec['level'])
        for n in rec['items']: rounds_by_item.setdefault(n, []).append(ts)
        if rec['row'].get('head_sha'): m['shas'].append(str(rec['row']['head_sha']))
    levels = {'L1': 0, 'L2': 0, 'L3': 0, 'unknown': 0}
    for m in dirs.values(): levels[max((l for l in m['levels'] if l != 'unknown'), key=lambda x: int(x[1:]), default='unknown')] += 1
    verdicts, missing = [], 0
    for rid in sorted(dirs):
        meta = dirs[rid]; v = _run_verdict(meta['rec'])
        if v is None: missing += 1; continue
        summary = v['summary']
        verdicts.append({'dir': meta['label'], 'ts': meta['ts'], 'round': meta['round'], 'p0': v['p0'], 'p1': v['p1'], 'p2_count': v['p2_count'], 'blocking': v['blocking'], 'summary': summary, 'escalate': v['escalate'], 'sha': v['sha'], 'mrs': v['mrs'], 'items': v['items'], 'level': v['level'], 'repo': v['repo']})
    if missing: warnings.append(f'review_runs_missing_verdict:{missing}')
    mrs_win = [{'key': f"{row.get('repo', '')}#{iid}", 'iid': iid, 'state': row.get('state') or '', 'approval': row.get('approval') or '', 'ci': row.get('ci_summary') or '', 'threads': to_int(row.get('unresolved_threads')), 'sha': row.get('head_sha') or '', 'items': [to_int(x) for x in attempt(lambda: json.loads(row.get('linked_item_ids') or '[]'), []) if isinstance(x, int)]} for row in ledger if (iid := to_int(row.get('iid'))) and ((ts := parse_ts(row.get('updated_at')) or parse_ts(row.get('last_synced_at'))) is None or inwin(ts))]
    def related(v): return [i for i in mrs_win if i['iid'] in v['mrs'] or (v['items'] and set(i['items']) & set(v['items']))]
    def cand(v, sig): return {'id': ('MR ' + ','.join(m['key'] for m in related(v)[:2])) if related(v) else ('item:' + ','.join(str(n) for n in v['items'][:2]) if v['items'] else os.path.basename(str(v['dir']))), 'summary': v['summary'], 'signals': sorted(set(sig)), 'ts': v['ts'], 'dir': v['dir']}
    def miss_sig(v):
        sig = []
        for i in related(v):
            st = str((watches.get(i['key']) if isinstance(watches.get(i['key']), dict) else {}).get('last_status_summary') or '')
            if 'blocking_failed' in st or 'blocking_failed' in i['ci']: sig.append('CI blocking_failed')
            elif 'failed' in i['ci'].lower() or 'terminal/failed' in st: sig.append('CI ' + (i['ci'] or 'failed'))
            if i['threads'] > 0: sig.append(f"unresolved_threads={i['threads']}")
            elif threads_open.get(i['iid'], 0) > 0: sig.append(f"threads_open={threads_open[i['iid']]}")
        for n in v['items']:
            if later := sum(1 for t in rounds_by_item.get(n, []) if t > v['ts']) + sum(1 for t, _ in items_ctx['comment_texts'].get(n, []) if t > v['ts']): sig.append(f'后续返工轮次/评论+{later}')
        return sig
    def over_sig(v):
        sig = ['关键词:' + m.group(0) for m in [re.search(r'误判|误报|过度|REJECT_BLOAT|已按设计|降级(?:为|至|到)?\s*P[23]|改定\s*P[23]|实为\s*P[23]', v['summary'])] if m]
        if v['sha']:
            sig += ['同SHA后续放行' for o in verdicts if o is not v and not o['blocking'] and o['ts'] > v['ts'] and o['sha'] == v['sha'] and ((set(o['mrs']) & set(v['mrs'])) or (set(o['items']) & set(v['items'])))]
            sig += ['MR同SHA已' + tag for i in related(v) if i['sha'] == v['sha'] for tag in (('merged',) if str(i['state']).strip().lower() == 'merged' else ()) + (('approved',) if str(i['approval']).strip() else ())]
        return sig
    missed = sorted([cand(v, s) for v in verdicts if not (v['blocking'] or v['p0'] or v['p1']) and (s := miss_sig(v))], key=lambda c: (-len(c['signals']), -c['ts']))
    over = sorted([cand(v, s) for v in verdicts if (v['blocking'] or (to_int(v['round']) >= 2 and (v['p0'] or v['p1']))) and (s := over_sig(v))], key=lambda c: (-len(c['signals']), -c['ts']))
    stats = {'runs': len(dirs), 'dispatches': n_disp, 'levels': levels, 'verdicts': len(verdicts), 'p0': sum(v['p0'] for v in verdicts), 'p1': sum(v['p1'] for v in verdicts), 'p2_count': sum(v['p2_count'] for v in verdicts), 'blocking': sum(1 for v in verdicts if v['blocking']), 'escalate_to_l2': sum(1 for v in verdicts if v['escalate'])}
    return {'skipped': False, 'stats': stats, 'missed': missed, 'overstrict': over, 'verdicts': verdicts}
def collect_rework(paths, start_ts, end_ts, items_ctx, warnings):
    ledger = query_rows(os.path.join(paths['state_dir'], 'mr_item_ledger.sqlite'), 'SELECT repo,iid,head_sha,title,ci_summary,updated_at,last_synced_at FROM mrs', (), warnings, 'mr_item_ledger')
    work_by_dispatch = {r['dispatch_id'] or '': to_int(r['n']) for r in query_rows(paths['work_db'], 'SELECT dispatch_id, COUNT(*) AS n FROM bot_work WHERE created_at>=? AND created_at<? GROUP BY dispatch_id', (int(start_ts * 1000), int(end_ts * 1000)), warnings, 'bot_work')}
    groups = {}
    def grp(gid):
        return groups.setdefault(gid, {'key': gid, 'shas': set(), 'entries': [], 'repos': set(), 'dispatch_links': 0, 'comment_hits': 0, 'failed_ci': 0, 'reasons': [], 'title': ''})
    by_gid = {}
    for rec in _wl_review_recs(paths, warnings):
        ts = rec['ts']
        if not (start_ts <= ts < end_ts): continue
        gid = ('item:' + str(rec['items'][0])) if rec['items'] else repo_name(rec['repo'] or rec['row'].get('id') or 'review')
        by_gid.setdefault(gid, []).append({'ts': ts, 'out_dir': '', 'head_sha': str(rec['row'].get('head_sha') or ''), 'run': rec, 'repo': rec['repo']})
    for gid, entries in by_gid.items():
        if len(entries) < 2: continue
        g = grp(gid)
        g['shas'].update(e['head_sha'] for e in entries if e['head_sha'])
        g['entries'].extend(entries)
        g['repos'].add(repo_name(gid) or '-')
        for e in entries:
            if e['repo']: g['repos'].add(repo_name(e['repo']))
        g['reasons'].append('强审>=2轮')
    for src, field, reason, minv in ((items_ctx['dispatch_links'], 'dispatch_links', 'dispatch链接>=4', 4), (items_ctx['comment_texts'], 'comment_hits', '返工评论>=3', 3)):
        for num, vals in src.items():
            if len(vals) >= minv:
                g = grp(f'item:{num}')
                g[field] = len(vals)
                g['reasons'].append(reason)
    for row in ledger:
        if ((ts := parse_ts(row.get('updated_at')) or parse_ts(row.get('last_synced_at'))) is not None and not (start_ts <= ts < end_ts)) or not (iid := to_int(row.get('iid'))) or not (m := re.search(r'failed\((\d+)\)', str(row.get('ci_summary') or ''))) or to_int(m.group(1)) < 2: continue
        g = grp(f"mr:{row.get('repo', '')}#{iid}")
        g.update(failed_ci=max(g['failed_ci'], to_int(m.group(1))), title=row.get('title') or '')
        g['repos'].add(str(row.get('repo') or '').split('/')[-1])
        if row.get('head_sha'): g['shas'].add(row['head_sha'])
        g['reasons'].append('多次失败CI')
    samples, missing = [], 0
    for g in groups.values():
        found = [(str((e.get('run') or {}).get('row', {}).get('id') or ''), _run_verdict(e['run']) if e.get('run') else None) for e in sorted(g['entries'], key=lambda x: -x['ts'])]
        missing += sum(1 for rid, v in found if rid and v is None)
        valid = [v for _, v in found if v is not None]
        pick = next((v for v in valid if v.get('blocking')), valid[0] if valid else {})
        num = to_int(g['key'].split(':', 1)[1]) if g['key'].startswith('item:') else 0
        title = items_ctx['titles'].get(num, '') if num else g['title']
        summary = str(pick.get('summary') or '') or (max(items_ctx['comment_texts'].get(num, []), default=('', ''), key=lambda x: x[0])[1] if num else '') or title or g['key']
        name = f'Item #{num} {title}'.strip() if num else f"{g['key']} {title}".strip()
        workers = sum(work_by_dispatch.get(ref.split(':', 1)[1], 0) for ref in items_ctx['dispatch_links'].get(num, set())) if num else 0
        btext = re.sub(r'\[scope\s*:[^\]]*\]|(?<![A-Za-z])scope\s*[:=：]\s*[A-Za-z0-9_-]+|(?:本次)?验证范围(?:\s*[:：]\s*|\s+)[^。；;\n]*', ' ', ' '.join([name, summary, ' '.join(g['reasons'])]))
        bucket = next((nm for nm, pat in BUCKETS if re.search(pat, btext, re.I)), '其他')
        samples.append({'key': g['key'], 'name': name, 'summary': summary, 'metric': f"R={len(g['entries'])} SHA={len(g['shas'])}" + ''.join(f' {k}={v}' for k, v in (('disp', g['dispatch_links']), ('workers', workers), ('评论', g['comment_hits']), ('CI失败', g['failed_ci'])) if v), 'repos': ','.join(sorted(g['repos'])) or '-', 'bucket': bucket, 'score': len(g['entries']) * 3 + len(g['shas']) * 2 + g['dispatch_links'] + g['comment_hits'] * 2 + g['failed_ci'] * 2, 'reasons': sorted(set(g['reasons']))})
    if missing: warnings.append(f'rework_verdict_missing:{missing}')
    samples.sort(key=lambda s: (-s['score'], s['key']))
    clusters = {**{name: 0 for name, _ in BUCKETS}, '其他': 0}
    for s in samples: clusters[s['bucket']] += 1
    return {'skipped': False, 'counts': {'multi_round': sum(1 for g in groups.values() if len(g['entries']) >= 2), 'multi_fix': len(groups), 'samples': len(samples), 'work_rows_7d': sum(work_by_dispatch.values())}, 'clusters': clusters, 'samples': samples}
def collect_profile(paths, start_ts, end_ts, items_ctx, warnings):
    prof = {'path': paths['profile_doc'], 'exists': False, 'mtime': 0, 'mtime_str': '', 'h2': [], 'todo': []}
    try:
        text = read_text(p := paths['profile_doc'])
        prof.update(exists=True, mtime=(st := os.stat(p)).st_mtime, mtime_str=dt.datetime.fromtimestamp(st.st_mtime, CST).strftime('%Y-%m-%d %H:%M'), h2=[ln[3:].strip() for ln in text.splitlines() if ln.startswith('## ')], todo=[re.sub(r'^\s*[-*]\s*', '', ln).strip() for ln in text.splitlines() if '待共建' in ln and not ln.lstrip().startswith('>')])
    except Exception as exc: warnings.append('missing:profile_doc' if isinstance(exc, FileNotFoundError) else 'error:profile_doc:' + type(exc).__name__)
    clues = []
    perf_root = paths['performance_root']
    if os.path.isdir(perf_root):
        name_re, kw = re.compile(r'^(summary\.md|report\.md|conclusion.*\.md|README\.md)$'), re.compile(r'P99|QPS|SLA|吞吐|BS|并发|L20|MLU580|结论|建议')
        for p in iter_files(perf_root, skip_dirs=('bench-runner',), skip_dir_prefix=('out-r',)):
            if not name_re.match(name := os.path.basename(p)) or name in ('tables.md', 'search-journal.md') or not start_ts <= (mt := os.path.getmtime(p)) < end_ts: continue
            head = attempt(lambda: read_text(p, 2048))
            if head is None: continue
            lines = head.splitlines()
            clues.append({'source': 'performance', 'path': os.path.relpath(p, perf_root), 'title': clip(next((ln.lstrip('# ').strip() for ln in lines if ln.startswith('#')), os.path.basename(os.path.dirname(p))), 100), 'ts': mt, 'snippet': clip(' / '.join(ln for ln in lines if kw.search(ln))[:160], 160)})
    else: warnings.append('missing:performance_root')
    mem_kw = re.compile(r'production-reality-profile|线上画像|P99|QPS|SLA|实机压测|MLU580|分时流量|待共建')
    for b in ('bot', 'bot-3', 'bot-4'):
        root = os.path.join(paths['bots_root'], b, 'memory')
        for p in iter_files(root, exts='.md', skip_dirs=('handoff-cards',), skip_prefix=('daily-review-', 'last-home-tail')):
            mt = os.path.getmtime(p)
            hits = [clip(ln, 140) for ln in ((attempt(lambda: read_text(p, 65536)) if start_ts <= mt < end_ts else '') or '').splitlines() if mem_kw.search(ln)]
            if hits: clues.append({'source': 'memory', 'path': f'{b}/memory/{os.path.relpath(p, root)}', 'title': clip(hits[0], 100), 'ts': mt, 'snippet': hits[0]})
    item_kw = re.compile(r'production-reality-profile|线上画像|待共建|实机压测|L20|MLU580|SLA|P99|QPS')
    latest = {rec['num']: {'source': 'item', 'path': str(rec['num']), 'title': clip(rec['title'], 100), 'ts': rec['ts'], 'snippet': clip(rec['title'] or rec['description'], 140)} for rec in items_ctx['updates'] if item_kw.search(rec['title'] + ' ' + rec['description'])}
    for ev in items_ctx['events']:
        text = event_text(ev['kind'], ev['data'])
        if text and item_kw.search(text) and (ev['num'] not in latest or ev['ts'] >= latest[ev['num']]['ts']): latest[ev['num']] = {'source': 'item_event', 'path': str(ev['num']), 'title': clip(items_ctx['titles'].get(ev['num'], '') or text, 100), 'ts': ev['ts'], 'snippet': clip(text, 140)}
    clues = [{**c, 'after_profile': bool(prof['exists'] and c['ts'] > prof['mtime']), 'overthrow': bool(re.search(r'推翻|修正|过期|不再|改按|替代', c['title'] + ' ' + c['snippet']))} for c in clues + list(latest.values())]
    clues.sort(key=lambda c: (-int(c['after_profile']), -c['ts'], c['path']))
    return {'skipped': False, 'profile': prof, 'clues': clues, 'overthrow_candidates': [c for c in clues if c['overthrow']]}
def collect_assets(paths, cfg, skip_project_a, start_ts, end_ts, as_of_str, warnings):
    assets = {'project_a': {'skipped': bool(skip_project_a), 'reason': str(cfg.get('skip_project_a_reason') or '')}}
    if not skip_project_a: assets['project_a'].update(git_stats(paths['project_a_repo'], warnings, 'project_a_repo', start_ts, end_ts) or {'error': True})
    ws = paths['skills_workspace_root']
    if not os.path.isdir(ws): warnings.append('missing:skills_workspace_root')
    sk = {'repo': git_stats(paths['skills_repo'], warnings, 'skills_repo', start_ts, end_ts), 'evidence_dirs': sorted(d for d in attempt(lambda: os.listdir(ws), []) if '-evidence' in d and os.path.isdir(os.path.join(ws, d))), 'bot_skills': {'files': 0, 'lines': 0, 'bytes': 0, 'stray_root_docs': []}, 'claude_skills': {}}
    for b, t in ((b, tree_stats(os.path.join(paths['bots_root'], b, 'skills'), skip_dirs=('__pycache__',))) for b in BOTS):
        for k in ('files', 'lines', 'bytes'): sk['bot_skills'][k] += t[k]
        sk['bot_skills']['stray_root_docs'] += [f"{b}/{x['path']}" for x in t['items'] if '/' not in x['path'] and x['path'] != 'SKILL.md']
    cd = os.path.join(paths['claude_dir'], 'skills')
    if not os.path.isdir(cd): warnings.append('missing:claude_skills')
    links = [n for n in sorted(attempt(lambda: os.listdir(cd), [])) if os.path.islink(os.path.join(cd, n))]
    sk['claude_skills'] = {'total': len(links), 'broken': len(broken := [n for n in links if not os.path.exists(os.path.join(cd, n))]), 'broken_names': broken}
    assets['skills'] = sk
    sr = [{'path': os.path.basename(p), 'bytes': stt['bytes'], 'lines': stt['lines'], 'over_8k': stt['bytes'] > 8192} for p in sorted(glob.glob(os.path.join(paths['bots_root'], 'shared-rules', '*.md'))) if (stt := file_stats(p)) is not None]
    active, archive, dormant, names = [], [], [], {}
    for b, bd in ((b, os.path.join(paths['bots_root'], b)) for b in BOTS):
        for fn in ('SOUL.md', 'MEMORY.md'):
            if (stt := file_stats(p := os.path.join(bd, fn))) is not None: active.append({'path': f'{b}/{fn}', 'bytes': stt['bytes'], 'lines': stt['lines'], 'mtime': os.path.getmtime(p)})
        for x in tree_stats(os.path.join(bd, 'memory'), exts='.md', skip_dirs=('handoff-cards',))['items']:
            rec = {'path': f"{b}/memory/{x['path']}", 'bytes': x['bytes'], 'lines': x['lines'], 'mtime': x['mtime']}
            (archive if x['path'].startswith('archive/') else active).append(rec)
            if not x['path'].startswith('archive/') and rec['mtime'] < end_ts - 14 * 86400: dormant.append({**rec, 'days': int((end_ts - rec['mtime']) // 86400)})
            names.setdefault(os.path.basename(x['path']), []).append(rec['path'])
    def agg(lst): return {'files': len(lst), 'lines': sum(x['lines'] for x in lst), 'bytes': sum(x['bytes'] for x in lst), 'items': sorted(lst, key=lambda x: (-x['lines'], x['path']))}
    rm = {'shared_rules': {'files': len(sr), 'lines': sum(x['lines'] for x in sr), 'bytes': sum(x['bytes'] for x in sr), 'over_8k': [x for x in sr if x['over_8k']], 'items': sr}, 'active': agg(active), 'archive': agg(archive), 'dormant': sorted(dormant, key=lambda x: (-x['days'], x['path'])), 'duplicate_names': [{'name': n, 'paths': ps} for n, ps in sorted(names.items()) if len(ps) > 1], 'prev_total_lines': None, 'delta_lines': None, 'delta_label': 'Week-0 基线'}
    rm['total_lines'], rm['total_files'] = rm['active']['lines'] + rm['archive']['lines'] + rm['shared_rules']['lines'], rm['active']['files'] + rm['archive']['files'] + rm['shared_rules']['files']
    rm['top_big'] = sorted([x for x in active if x['bytes'] > 8192] + [x for x in sr if x['over_8k']], key=lambda x: (-x['bytes'], x['path']))
    arcs = sorted((m.group(1), os.path.join(paths['live_dir'], n)) for n in attempt(lambda: os.listdir(paths['live_dir']), []) if (m := re.match(r'^weekly_retro_(\d{4}-\d{2}-\d{2})\.json$', n)) and m.group(1) < as_of_str)
    prev = next((v for _, p in reversed(arcs) if isinstance(v := attempt(lambda p=p: load_json(p)), dict) and v), None)
    if prev is None: prev = attempt(lambda: load_json(paths['prev_snapshot']))
    if isinstance(prev, dict) and isinstance(prev.get('meta'), dict) and prev['meta'].get('as_of') == as_of_str: prev = None
    if isinstance(prev, dict) and isinstance(prev.get('assets'), dict) and (pt := attempt(lambda: int(prev['assets']['rules_memory']['total_lines']))) is not None: rm.update(prev_total_lines=pt, delta_lines=rm['total_lines'] - pt, delta_label=f"周净增 {rm['total_lines'] - pt:+d} 行")
    assets['rules_memory'] = rm
    ls, all_scripts = {'groups': {}, 'top_scripts': [], 'suspects': [], 'orca_setups': {}}, []
    rc, cout, _ = run_cmd(['crontab', '-l'], timeout=5)
    cron_text = cout if rc == 0 else fail(warnings, 'crontab_unavailable', '')
    for gname, root, pats in (('hooks', os.path.join(paths['claude_dir'], 'hooks'), ('*.py',)), ('patrol_scripts', os.path.join(paths['bots_root'], 'bot', 'patrol', 'scripts'), ('*.py',)), ('bot4_scripts', os.path.join(paths['bots_root'], 'bot-4', 'scripts'), ('*.py', '*.mjs', '*.sh')), ('shared_rules_py', os.path.join(paths['bots_root'], 'shared-rules'), ('*.py',))):
        files = [{'path': p, 'name': os.path.basename(p), 'group': gname, 'lines': stt['lines'], 'bytes': stt['bytes'], 'mtime': os.path.getmtime(p)} for p in sorted({p for pat in pats for p in glob.glob(os.path.join(root, pat))}) if os.path.isfile(p) and (stt := file_stats(p)) is not None]
        if not os.path.isdir(root): warnings.append(f'missing:{gname}_dir')
        t = tree_stats(os.path.join(root, 'tests'), exts='.py', skip_dirs=('__pycache__',))
        ls['groups'][gname] = {'root': root, 'files': len(files), 'lines': sum(x['lines'] for x in files), 'bytes': sum(x['bytes'] for x in files), 'tests_files': t['files'], 'tests_lines': t['lines']}
        all_scripts += files
    ls['top_scripts'] = sorted(all_scripts, key=lambda x: (-x['lines'], -x['bytes'], x['path']))
    def reasons(s): return [r for r in ('shadow/bak' if '_shadow' in s['name'] or '.bak' in s['name'] else '', ('>14d未动（cron未知）' if not cron_text else ('>14d未动且非cron引用' if s['name'] not in cron_text else '')) if s['mtime'] < end_ts - 14 * 86400 else '') if r]
    ls['suspects'] = sorted([{**s, 'reasons': rs, 'days': int((end_ts - s['mtime']) // 86400)} for s in all_scripts if (rs := reasons(s))], key=lambda x: (0 if 'shadow/bak' in x['reasons'] else 1, -x['days'], x['path']))
    if not os.path.isdir(paths['orca_setups_repo']): warnings.append('missing:orca_setups_repo')
    elif (nd := git_numstat(paths['orca_setups_repo'], start_ts, end_ts)) is None: warnings.append('error:orca_setups_git')
    else: ls['orca_setups'] = {'repo': paths['orca_setups_repo'], 'added_7d': nd[0], 'deleted_7d': nd[1], 'net_7d': nd[0] - nd[1]}
    assets['local_setup'] = ls
    return assets
def fsize(x): return f"{x['path']}({x['lines']}行/{x['bytes']}B)"
def fmt_list(items, cap, fmt): return ', '.join(fmt(x) for x in items[:min(cap, len(items))]) or '无'
def fmt_dups(lst, cap): return '; '.join('dup×%d: %s' % (len(g), ','.join(g[:3])) for g in lst[:min(3, cap)]) or '无'
def render_review(sec, cap, n):
    st, lv = sec['stats'], sec['stats']['levels']
    out = [TITLES['review'], f"- 统计：审查轮次={st['runs']}（L1={lv.get('L1', 0)} L2={lv.get('L2', 0)} L3={lv.get('L3', 0)} unknown={lv.get('unknown', 0)}；dispatch席位={st.get('dispatches', 0)}）｜verdict={st['verdicts']} p0={st['p0']} p1={st['p1']} p2={st['p2_count']} blocking={st['blocking']} ESCALATE_TO_L2={st['escalate_to_l2']}"]
    if cap == 0: return out + [f"- 已压缩：审查轮次={st['runs']} verdict={st['verdicts']} p0={st['p0']} p1={st['p1']} blocking={st['blocking']} ESCALATE_TO_L2={st['escalate_to_l2']}"]
    for label, key in (('疑似漏判候选', 'missed'), ('疑似误判/过严候选', 'overstrict')):
        items = sec[key]
        out += [f"- {label}（共{len(items)}，Top{min(6, cap)}）：" + ('' if items else '无')] + [f"  - {c['id']}｜{clip(c['summary'], n)}｜交叉信号: {', '.join(c['signals'])}" for c in items[:min(6, cap)]]
    return out
def render_rework(sec, cap, n):
    if cap == 0: return [TITLES['rework'], f"- 已压缩：强审>=2轮={sec['counts']['multi_round']} 多轮修复={sec['counts']['multi_fix']} 样本={len(sec['samples'])}"]
    samples = sec['samples']
    out = [TITLES['rework'], '- 聚类：' + ' / '.join(f'{k}={v}' for k, v in sec['clusters'].items()), f"- Top {min(8, cap)} 最贵返工样本（共{len(samples)}）：" + ('' if samples else '无')]
    if samples:
        out += ['  | 样本 | 轮次/SHA | 仓/模块 | 原始打回摘要 |', '  |---|---|---|---|'] + [f"  | {clip(s['name'], 50)} | {s['metric']} | {clip(s['repos'], 30)} | {clip(s['summary'], min(100, n))} |" for s in samples[:min(8, cap)]]
    return out
def render_profile(sec, cap, n):
    if cap == 0: return [TITLES['profile'], f"- 已压缩：画像存在={sec['profile']['exists']} 待共建={len(sec['profile']['todo'])} 线索={len(sec['clues'])} 推翻候选={len(sec['overthrow_candidates'])}"]
    p, clues = sec['profile'], sec['clues']
    out = [TITLES['profile'], f"- 画像：{p['path']} ｜ mtime={p['mtime_str'] or '缺失'} ｜ H2节={len(p['h2'])}: {' / '.join(clip(x, 30) for x in p['h2'])}", f"- 当前画像待共建项：{len(p['todo'])}" + ('：' + '；'.join(clip(x, 80) for x in p['todo']) if p['todo'] else '（无）'), f"- 近7天实证线索（共{len(clues)}，Top{min(8, cap)}，晚于画像mtime标⚠️待补）：" + ('' if clues else '无')]
    out += [f"  - [{'⚠️待补' if c['after_profile'] else '已同步/早于画像mtime'}] {dt.datetime.fromtimestamp(c['ts'], CST).strftime('%Y-%m-%d')} {c['source']}:{clip(c['path'], 50)}｜{clip(c['title'], n)}｜{clip(c['snippet'], n)}" for c in clues[:min(8, cap)]]
    oc = sec['overthrow_candidates']
    out += ([f"- 可能过期/被推翻旧基线候选（共{len(oc)}）："] + [f"  - ⚠️可能推翻 {dt.datetime.fromtimestamp(c['ts'], CST).strftime('%Y-%m-%d')} {clip(c['path'], 50)}｜{clip(c['snippet'], n)}" for c in oc[:min(4, cap)]]) if oc else ['- 可能过期/被推翻旧基线候选：本周期未检出推翻信号']
    return out
def render_assets(sec, cap, n):
    mt, sk, rm, ls = sec['project_a'], sec['skills'], sec['rules_memory'], sec['local_setup']
    if cap == 0: return [TITLES['assets'], f"- 已压缩：project_a跳过={bool(mt.get('skipped'))} skills仓={(sk.get('repo') or {}).get('files', '-')} 规则记忆文件={rm.get('total_files', 0)} 本地脚本={sum(g['files'] for g in ls['groups'].values())}"]
    skip_line = f"⏸️ 暂跳过（{mt.get('reason') or ''}；config.skip_project_a=true 或传 --include-project_a 一键开启）"
    repo, bs, cs, sr, osi = sk.get('repo') or {}, sk['bot_skills'], sk['claude_skills'], rm['shared_rules'], ls['orca_setups']
    mt_cells = ('-', '-', '-', skip_line) if mt.get('skipped') else (('扫描失败', '-', '-', '见 warnings') if mt.get('error') else (mt['files'], mt['lines'], f"{mt['net_7d']:+d}", 'Top大文件/重复休眠见下'))
    out = [TITLES['assets'], '  | 资产 | 文件数 | 总行数 | 7天净增 | 备注 |', '  |---|---|---|---|---|',
           f"  | project_a | {mt_cells[0]} | {mt_cells[1]} | {mt_cells[2]} | {mt_cells[3]} |",
           f"  | Skill | {repo.get('files', 0) + bs['files']} | {repo.get('lines', 0) + bs['lines']} | {repo.get('net_7d', 0):+d} | evidence目录={len(sk['evidence_dirs'])}; bot零散根文档={len(bs['stray_root_docs'])}; claude symlink={cs['total']} 失效={cs['broken']} |",
           f"  | 规则与记忆 | {rm['total_files']} | {rm['total_lines']} | {rm['delta_label']} | shared-rules超8KB={len(sr['over_8k'])}; 活跃={rm['active']['files']} 归档={rm['archive']['files']}; 休眠={len(rm['dormant'])} 重名={len(rm['duplicate_names'])} |",
           f"  | 本地Setup | {sum(g['files'] for g in ls['groups'].values())} | {sum(g['lines'] for g in ls['groups'].values())} | {osi.get('net_7d', 0):+d} | 测试行数={sum(g['tests_lines'] for g in ls['groups'].values())}（{sum(g['tests_files'] for g in ls['groups'].values())}文件）; orca_setups净增={osi.get('net_7d', '-')} |"]
    if mt.get('skipped'): out.append(f"- project_a：{skip_line}")
    elif not mt.get('error'): out += ['- project_a Top大文件：' + fmt_list(mt['top_files'], cap, fsize), f"- project_a 重复/疑似休眠：{fmt_dups(mt['duplicates'], cap)}｜休眠: {', '.join(mt['dormant'][:min(6, cap)]) or '无'}"]
    out.append('- Skill Top大文件：' + fmt_list(repo.get('top_files') or [], cap, fsize))
    out.append(f"- Skill 重复/疑似休眠：{fmt_dups(repo.get('duplicates') or [], cap)}｜休眠: {', '.join((repo.get('dormant') or [])[:min(6, cap)]) or '无'}｜根目录零散文档: {', '.join(bs['stray_root_docs'][:min(6, cap)]) or '无'}")
    out.append(f"- 规则与记忆 Top大文件(>8KB)：{fmt_list(rm['top_big'], cap, lambda x: '%s(%dB)' % (x['path'], x['bytes']))}｜shared-rules超8KB: {', '.join(x['path'] for x in sr['over_8k'][:min(6, cap)]) or '无'}")
    out.append("- 规则与记忆 休眠/重名：休眠: " + (', '.join('%s(%dd)' % (x['path'], x['days']) for x in rm['dormant'][:min(6, cap)]) or '无') + '｜重名: ' + (', '.join('%s×%d' % (x['name'], len(x['paths'])) for x in rm['duplicate_names'][:min(6, cap)]) or '无'))
    out.append('- 本地Setup Top大脚本：' + fmt_list(ls['top_scripts'], cap, fsize))
    out.append('- 本地Setup 疑似冗余/休眠/影子：' + fmt_list(ls['suspects'], cap, lambda x: '%s[%s]' % (x['name'], '/'.join(x['reasons']))))
    return out
def render_pack(snap, level=0):
    meta, cap, n = snap['meta'], CAPS[level][0], CAPS[level][1]
    out = [f"# 周级别大样本回顾事实包（{meta['label'] or '周度'}）", f"- 周期：{meta['period']['start']} ~ {meta['period']['end']} ｜ 生成：{meta['generated_at']} CST ｜ 窗口：{meta['window_days']}天", f"- 跳过项：skipped=[{', '.join(meta['skipped_display']) or '无'}]", f"- 降级/缺失数据源警告：{len(snap['warnings'])}"]
    for key, fn in (('review', render_review), ('rework', render_rework), ('profile', render_profile), ('assets', render_assets)):
        out += [TITLES[key], REVIEW_SKIP_LINE if key == 'review' else SECTION_SKIP_LINE] if snap[key].get('skipped') else fn(snap[key], cap, n)
    return '\n'.join(out) + '\n'
def build_pack(snap, max_bytes):
    for level in range(len(CAPS)):
        if len(md := render_pack(snap, level).encode('utf-8')) <= max_bytes: return md.decode('utf-8'), level
    if len((fixed := '\n'.join(['# 周级别大样本回顾事实包', *TITLES.values()]) + '\n').encode('utf-8')) <= max_bytes: return fixed, len(CAPS)
    raise ValueError(f'max_bytes too small to keep 4 section headings: {max_bytes}')
def write_atomic(path, text):
    parent = os.path.dirname(os.path.abspath(path)) or '.'
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp_weekly_retro_', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh: fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError): os.unlink(tmp)
        raise
def emit(obj): print(json.dumps(obj, ensure_ascii=False))
def emit_error(msg): return emit({'ok': False, 'error': msg}) or 2
def run_aggregate(args, t0):
    warnings = []
    cfg, cfg_path = load_config(args.config, warnings)
    paths = resolve_paths(cfg)
    now_cst = dt.datetime.now(CST)
    as_of_str = args.as_of or now_cst.strftime('%Y-%m-%d')
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', as_of_str): return emit_error('invalid_as_of:' + as_of_str)
    as_of = dt.datetime.strptime(as_of_str, '%Y-%m-%d').replace(tzinfo=CST)
    window_days = args.window_days if args.window_days is not None else to_int(cfg.get('window_days'), 7)
    max_bytes = args.max_bytes if args.max_bytes is not None else to_int(cfg.get('max_pack_bytes'), 14000)
    start_date = as_of - dt.timedelta(days=max(0, window_days - 1))
    start_ts, end_ts = start_date.timestamp(), as_of.timestamp() + 86400
    requested = list(cfg.get('skip_sections') or []) + [x.strip() for x in str(args.skip_sections or '').split(',') if x.strip()] + (['review'] if args.week0 else [])
    warnings += [f'unknown_section:{s}' for s in requested if s not in SECTIONS]
    skipped = [s for s in SECTIONS if s in requested]
    skip_project_a = False if args.include_project_a else (True if (args.skip_project_a or args.week0) else bool(cfg.get('skip_project_a', True)))
    label = args.label if args.label is not None else ('Week-0' if args.week0 else '')
    skipped_display = list(skipped) + ([f"project_a({cfg.get('skip_project_a_reason') or 'config.skip_project_a=true'})"] if skip_project_a else [])
    items_ctx = load_items_ctx(paths, start_ts, end_ts, warnings) if any(s not in skipped for s in ('review', 'rework', 'profile')) else {'titles': {}, 'events': [], 'updates': [], 'dispatch_links': {}, 'comment_texts': {}}
    secs = {k: ({'skipped': True} if k in skipped else fn(paths, start_ts, end_ts, items_ctx, warnings)) for k, fn in (('review', collect_review), ('rework', collect_rework), ('profile', collect_profile))}
    secs['assets'] = {'skipped': True} if 'assets' in skipped else collect_assets(paths, cfg, skip_project_a, start_ts, end_ts, as_of_str, warnings)
    warnings = list(dict.fromkeys(warnings))
    meta = {'as_of': as_of_str, 'period': {'start': start_date.strftime('%Y-%m-%d'), 'end': as_of_str}, 'label': label, 'generated_at': now_cst.strftime('%Y-%m-%d %H:%M'), 'window_days': window_days, 'max_bytes': max_bytes, 'skipped': skipped, 'skipped_display': skipped_display, 'skip_project_a': skip_project_a, 'config_path': cfg_path, 'live_dir': paths['live_dir']}
    snap = {'meta': meta, 'warnings': warnings, **secs}
    pack, level = build_pack(snap, max_bytes)
    pack_bytes = len(pack.encode('utf-8'))
    snap['pack'] = {'bytes': pack_bytes, 'trim_level': level, 'max_bytes': max_bytes}
    out_dir = paths['live_dir'] if (live := bool(args.live and not args.dry_run)) else (args.out_dir or DEFAULT_OUT_DIR)
    pack_path, snap_path = os.path.join(out_dir, 'weekly_retro_pack.md'), os.path.join(out_dir, 'weekly_retro_snapshot.json')
    snap_text = json.dumps(snap, ensure_ascii=False, indent=1) + '\n'
    write_atomic(pack_path, pack)
    write_atomic(snap_path, snap_text)
    if live:
        write_atomic(os.path.join(out_dir, f'weekly_retro_{as_of_str}.json'), snap_text)
        names = sorted(n for n in attempt(lambda: os.listdir(out_dir), []) if re.match(r'^weekly_retro_\d{4}-\d{2}-\d{2}\.json$', n))
        keep = max(0, to_int(cfg.get('keep_archive_weeks'), 12))
        for n in (names[:-keep] if keep else names): attempt(lambda n=n: os.unlink(os.path.join(out_dir, n)))
    emit({'ok': True, 'mode': 'live' if live else 'dry-run', 'as_of': as_of_str, 'period': meta['period'], 'label': label, 'skipped': skipped_display, 'skip_project_a': skip_project_a, 'warnings': warnings, 'warningCount': len(warnings), 'packPath': pack_path, 'snapshotPath': snap_path, 'packBytes': pack_bytes, 'maxBytes': max_bytes, 'trimLevel': level, 'sections': {k: ('skipped' if snap[k].get('skipped') else 'collected') for k in SECTIONS}, 'elapsedMs': int((time.monotonic() - t0) * 1000)})
    return 0
def run_deliver(args, t0):
    if not os.path.isfile(args.deliver): return emit_error('brief_missing:' + args.deliver)
    body = read_text(args.deliver)
    if '接收新对话首轮仅输出 NO_REPLY' not in body: body = body.rstrip('\n') + SILENT_TAIL + '\n'
    subject = args.subject or (dt.datetime.now(CST).strftime('%Y-%m-%d') + ' 周级别大样本回顾')
    env = {k: v for k, v in os.environ.items() if k not in ORCA_CALLER_IDENTITY_ENV_KEYS and not k.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES)}
    stripped = sorted(k for k in os.environ if k in ORCA_CALLER_IDENTITY_ENV_KEYS or k.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES))
    env.setdefault('TZ', 'Asia/Shanghai')
    orca_bin = env.get('ORCA_CLI_COMMAND') or shutil.which('orca', path=env.get('PATH')) or os.path.join(os.path.expanduser('~'), '.orca', 'cli', 'bin', 'orca')
    fd, tmp = tempfile.mkstemp(prefix='weekly_retro_deliver_', suffix='.md')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh: fh.write(body)
        cmd = [orca_bin, 'orchestration', 'send', '--from', BACKGROUND_SENDER, '--to', args.to, '--chat', 'new', '--type', 'handoff', '--subject', subject, '--body-file', tmp, '--json']
        checks = {'from_background': cmd[cmd.index('--from') + 1] == BACKGROUND_SENDER, 'chat_new': cmd[cmd.index('--chat') + 1] == 'new', 'type_handoff': cmd[cmd.index('--type') + 1] == 'handoff', 'body_file': cmd[cmd.index('--body-file') + 1] == tmp, 'no_chat_uuid': not any(re.search(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', a, re.I) for a in cmd), 'body_has_silent_tail': '接收新对话首轮仅输出 NO_REPLY' in body, 'env_identity_stripped': all(k not in env for k in ORCA_CALLER_IDENTITY_ENV_KEYS) and not any(k.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES) for k in env)}
        base = {'to': args.to, 'subject': subject, 'bodyBytes': len(body.encode('utf-8')), 'strippedEnvKeys': stripped, 'checks': checks}
        ok_checks = all(checks.values())
        if args.dry_run or not ok_checks:
            emit({'ok': ok_checks, 'mode': 'deliver-dry-run' if args.dry_run else 'deliver', 'sent': False, 'error': None if ok_checks else 'precheck_failed', 'command': cmd, **base, 'elapsedMs': int((time.monotonic() - t0) * 1000)})
            return 0 if (args.dry_run and ok_checks) else 1
        rc, out, err = run_cmd(cmd, timeout=30, env=env)
        parsed = attempt(lambda: json.loads(out) if out and out.strip() else None)
        mid = parsed['result']['messageId'].strip() if isinstance(parsed, dict) and isinstance(parsed.get('result'), dict) and isinstance(parsed['result'].get('messageId'), str) else ''
        ok = rc == 0 and isinstance(parsed, dict) and parsed.get('ok') is True and bool(mid)
        emit({'ok': ok, 'mode': 'deliver', 'sent': True, 'rc': rc, 'messageId': mid, **base, 'detail': '' if ok else (err or out or '').strip()[:200], 'elapsedMs': int((time.monotonic() - t0) * 1000)})
        return 0 if ok else 2
    finally:
        with contextlib.suppress(OSError): os.unlink(tmp)
def main(argv=None):
    t0 = time.monotonic()
    p = argparse.ArgumentParser(description='Weekly retro Stage 1 (read-only aggregation + safe deliver)')
    for flag, kw in (('--live', {'action': 'store_true'}), ('--dry-run', {'action': 'store_true'}), ('--out-dir', {}), ('--window-days', {'type': int}), ('--as-of', {}), ('--skip-sections', {}), ('--skip-project_a', {'action': 'store_true'}), ('--include-project_a', {'action': 'store_true'}), ('--week0', {'action': 'store_true'}), ('--label', {}), ('--config', {}), ('--max-bytes', {'type': int}), ('--deliver', {}), ('--to', {'default': 'bot:Planner'}), ('--subject', {})):
        p.add_argument(flag, **kw)
    return run_deliver(args, t0) if (args := p.parse_args(argv)).deliver else run_aggregate(args, t0)
if __name__ == '__main__':
    sys.exit(main())
