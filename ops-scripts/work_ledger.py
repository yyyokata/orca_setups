#!/usr/bin/env python3
"""Unified work ledger Stage 1: 9+1 tables, CLI, and read-only migration preview (stdlib only)."""
import argparse
import datetime
import glob
import json
import os
import re
import sqlite3
import sys
from urllib.parse import quote
sys.dont_write_bytecode = True
from common.fsutil import atomic_write_bytes, path_within
SCHEMA_VERSION = 1
DEFAULT_PREVIEW_OUT = os.path.expanduser('~/Workspace/.tmp/work_ledger_migrate_preview.md')
DEFAULT_OWNER_AUTHOR = 'your-username'
PHYSICAL_TMP = '/tmp'
def _fs(*values): return frozenset(values)
PROJECT_KINDS = _fs('business', 'infra', 'inbox'); MILESTONE_STATUSES = _fs('open', 'active', 'done', 'canceled')
ISSUE_STATUSES = _fs('open', 'active', 'done', 'canceled'); DEP_KINDS = _fs('blocks', 'relates_to')
TICKET_STATUSES = _fs('working', 'waiting', 'needs_you', 'handed_off', 'closed'); EXPECTED_SCOPES = _fs('small', 'medium', 'large')
WAIT_KINDS = _fs('external_approval', 'external_merge', 'env_window', 'owner_deferred', 'owner_paused', 'ci_running')
ACCEPTANCE_KINDS = _fs('mr_merge', 'deploy_smoke', 'ab_eval', 'deliverable'); ACCEPTANCE_STATUSES = _fs('pending', 'in_progress', 'passed', 'failed', 'waived')
MR_STATES = _fs('open', 'merged', 'closed'); MR_RELATIONS = _fs('deliverable', 'review_target', 'reference')
WORKER_ACTIONS = _fs('A0', 'A1', 'A2', 'A3', 'A4', 'A5'); REVIEW_LEVELS = _fs('L1', 'L2', 'L3')
RUN_VERDICTS = _fs('running', 'ok', 'blocked', 'paused', 'error'); BROADCAST_ENTITY_TYPES = _fs('issue', 'ticket', 'mr', 'acceptance')
ACTIVE_ITEM_STATUSES = _fs('planned', 'working', 'waiting', 'needs_you'); CLOSED_ITEM_STATUSES = _fs('done', 'canceled')
STAGE_MAP = {'plan': 'pending', 'code': 'in_progress', 'apply': 'in_progress', 'ab': 'in_progress', 'verified': 'passed'}
WAIT_KIND_MAP = {'owner-deferred': 'owner_deferred', 'external-approval': 'external_approval', 'external-merge': 'external_merge', 'env-window': 'env_window', 'owner-paused': 'owner_paused', 'ci-running': 'ci_running'}

class WorkLedgerError(Exception):
    def __init__(self, message, **details): super().__init__(message); self.details = details
    def payload(self): return {'error': str(self), 'error_type': type(self).__name__, **self.details}
class SchemaVersionError(WorkLedgerError): pass
class AcceptanceGateError(WorkLedgerError):
    def __init__(self, issue_id, unpassed):
        super().__init__(f'issue {issue_id} has {len(unpassed)} required acceptance(s) not passed/waived; use issue close --force-waive --reason <non-empty> to waive', issue_id=issue_id, unpassed_acceptances=unpassed)
def _in(values): return ','.join("'" + v + "'" for v in sorted(values))
SCHEMA_STATEMENTS = [
    f"CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ({_in(PROJECT_KINDS)})), description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    f"CREATE TABLE IF NOT EXISTS milestones (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT, title TEXT NOT NULL, goal TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ({_in(MILESTONE_STATUSES)})), target_date TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    f"CREATE TABLE IF NOT EXISTS issues (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT, milestone_id TEXT REFERENCES milestones(id) ON DELETE RESTRICT, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ({_in(ISSUE_STATUSES)})), remote_issue_ref TEXT, owner_card_item_id INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT)",
    f"CREATE TABLE IF NOT EXISTS issue_deps (issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, depends_on_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, dep_kind TEXT NOT NULL CHECK (dep_kind IN ({_in(DEP_KINDS)})), note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, PRIMARY KEY (issue_id, depends_on_id, dep_kind), CHECK (issue_id != depends_on_id))",
    f"CREATE TABLE IF NOT EXISTS mrs (repo TEXT NOT NULL, iid INTEGER NOT NULL, head_sha TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ({_in(MR_STATES)})), draft INTEGER NOT NULL DEFAULT 0 CHECK (draft IN (0, 1)), author TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', merge_status TEXT NOT NULL DEFAULT '', approval TEXT NOT NULL DEFAULT '', ci_summary TEXT NOT NULL DEFAULT '', unresolved_threads INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '', last_synced_at TEXT NOT NULL DEFAULT '', source_branch TEXT NOT NULL DEFAULT '', target_branch TEXT NOT NULL DEFAULT '', reviewers TEXT NOT NULL DEFAULT '', merged_at TEXT, files_changed INTEGER NOT NULL DEFAULT 0, prod_added INTEGER NOT NULL DEFAULT 0, prod_deleted INTEGER NOT NULL DEFAULT 0, test_added INTEGER NOT NULL DEFAULT 0, test_deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (repo, iid))",
    f"CREATE TABLE IF NOT EXISTS issue_mrs (issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, mr_repo TEXT NOT NULL, mr_iid INTEGER NOT NULL, relation TEXT NOT NULL CHECK (relation IN ({_in(MR_RELATIONS)})), created_at TEXT NOT NULL, PRIMARY KEY (issue_id, mr_repo, mr_iid), FOREIGN KEY (mr_repo, mr_iid) REFERENCES mrs(repo, iid) ON DELETE RESTRICT)",
    f"CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT, seq INTEGER NOT NULL CHECK (seq >= 1), from_bot TEXT NOT NULL, to_bot TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'working' CHECK (status IN ({_in(TICKET_STATUSES)})), wait_kind TEXT CHECK (wait_kind IS NULL OR wait_kind IN ({_in(WAIT_KINDS)})), wait_until TEXT, wait_reason TEXT, expected_scope TEXT NOT NULL DEFAULT 'medium' CHECK (expected_scope IN ({_in(EXPECTED_SCOPES)})), orca_item_id INTEGER, orca_chat_id TEXT, handoff_msg_id TEXT, latest_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT, UNIQUE (issue_id, seq), CHECK ((status = 'waiting' AND wait_kind IS NOT NULL) OR (status != 'waiting' AND wait_kind IS NULL)))",
    f"CREATE TABLE IF NOT EXISTS acceptances (id TEXT PRIMARY KEY, issue_id TEXT REFERENCES issues(id) ON DELETE RESTRICT, milestone_id TEXT REFERENCES milestones(id) ON DELETE RESTRICT, kind TEXT NOT NULL CHECK (kind IN ({_in(ACCEPTANCE_KINDS)})), title TEXT NOT NULL, criteria TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ({_in(ACCEPTANCE_STATUSES)})), required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)), mr_repo TEXT, mr_iid INTEGER, baseline_a TEXT, measured_b TEXT, metrics_json TEXT, evidence_ref TEXT, due_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, verified_at TEXT, CHECK ((issue_id IS NOT NULL) != (milestone_id IS NOT NULL)), CHECK ((mr_repo IS NULL) = (mr_iid IS NULL)), CHECK (kind = 'mr_merge' OR (mr_repo IS NULL AND mr_iid IS NULL)), FOREIGN KEY (mr_repo, mr_iid) REFERENCES mrs(repo, iid) ON DELETE RESTRICT)",
    f"CREATE TABLE IF NOT EXISTS worker_runs (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id) ON DELETE RESTRICT, dispatch_id TEXT, bot_name TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ({_in(WORKER_ACTIONS)})), review_level TEXT CHECK (review_level IS NULL OR review_level IN ({_in(REVIEW_LEVELS)})), model TEXT NOT NULL, effort TEXT, round_no INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1), verdict TEXT CHECK (verdict IS NULL OR verdict IN ({_in(RUN_VERDICTS)})), summary TEXT, metrics_json TEXT, started_at TEXT NOT NULL, finished_at TEXT)",
    f"CREATE TABLE IF NOT EXISTS broadcast_cursors (entity_type TEXT NOT NULL CHECK (entity_type IN ({_in(BROADCAST_ENTITY_TYPES)})), entity_key TEXT NOT NULL, slot_key TEXT NOT NULL DEFAULT '', seen_hash TEXT NOT NULL DEFAULT '', owner_ack_sha TEXT, decided_note TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (entity_type, entity_key))",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_inbox_insert BEFORE INSERT ON milestones WHEN (SELECT kind FROM projects WHERE id = NEW.project_id) = 'inbox' BEGIN SELECT RAISE(ABORT, 'milestone_inbox_forbidden: project kind=inbox cannot own milestones'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_inbox_update BEFORE UPDATE OF project_id ON milestones WHEN (SELECT kind FROM projects WHERE id = NEW.project_id) = 'inbox' BEGIN SELECT RAISE(ABORT, 'milestone_inbox_forbidden: project kind=inbox cannot own milestones'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_projects_kind_inbox BEFORE UPDATE OF kind ON projects WHEN NEW.kind = 'inbox' AND EXISTS (SELECT 1 FROM milestones WHERE project_id = NEW.id) BEGIN SELECT RAISE(ABORT, 'project_inbox_forbidden: project with milestones cannot become inbox'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_issues_milestone_insert BEFORE INSERT ON issues WHEN NEW.milestone_id IS NOT NULL AND COALESCE((SELECT project_id FROM milestones WHERE id = NEW.milestone_id), '') != NEW.project_id BEGIN SELECT RAISE(ABORT, 'issue_milestone_project_mismatch: issue.project_id must match milestone.project_id'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_issues_milestone_update BEFORE UPDATE OF project_id, milestone_id ON issues WHEN NEW.milestone_id IS NOT NULL AND COALESCE((SELECT project_id FROM milestones WHERE id = NEW.milestone_id), '') != NEW.project_id BEGIN SELECT RAISE(ABORT, 'issue_milestone_project_mismatch: issue.project_id must match milestone.project_id'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_project_issues BEFORE UPDATE OF project_id ON milestones WHEN NEW.project_id != OLD.project_id AND EXISTS (SELECT 1 FROM issues WHERE milestone_id = NEW.id) BEGIN SELECT RAISE(ABORT, 'milestone_project_change_forbidden: milestone has bound issues'); END",
]
for _name, _table, _cols in (
        ('idx_milestones_project', 'milestones', 'project_id'), ('idx_issues_project', 'issues', 'project_id'),
        ('idx_issues_milestone', 'issues', 'milestone_id'), ('idx_issue_deps_dep', 'issue_deps', 'depends_on_id'),
        ('idx_issue_mrs_mr', 'issue_mrs', 'mr_repo, mr_iid'), ('idx_tickets_issue', 'tickets', 'issue_id'),
        ('idx_acceptances_issue', 'acceptances', 'issue_id'), ('idx_acceptances_milestone', 'acceptances', 'milestone_id'),
        ('idx_worker_runs_ticket', 'worker_runs', 'ticket_id')):
    SCHEMA_STATEMENTS.append(f'CREATE INDEX IF NOT EXISTS {_name} ON {_table}({_cols})')
SEED_PROJECTS = [('service-a', 'ServiceA', 'business', 'ServiceA 调优与编排仓库'), ('service-b', 'ServiceB', 'business', 'Org Torch ServiceB 推理优化'), ('pilot', 'Pilot', 'business', 'Erdos Pilot 服务'),
                 ('serving-skills', 'Serving Skills', 'business', 'Serving 通用技能仓'), ('local-env', 'Local Env', 'infra', '本地环境、运维与IM桥接'), ('misc', 'Misc / Inbox', 'inbox', '未归类事项收件箱')]
SEED_MILESTONES = [
    ('M-MT-Refactor', 'service-a', 'ServiceA 重构', '编排层精简与 Unified Core'), ('M-MT-Diurnal', 'service-a', 'ServiceA 复盘与日报', '每日复盘与周期回顾'), ('M-MT-TagRSI', 'service-a', 'ServiceA Tag 与 RSI', '标签迁移与自动改进'), ('M-MT-Sandbox', 'service-a', 'ServiceA Sandbox', '隔离沙箱与端到端检查'),
    ('M-MT-CIReview', 'service-a', 'ServiceA CI 与审查', 'CI 与代码审查机制'), ('M-MT-Snapshot', 'service-a', 'ServiceA Snapshot', '快照迁移与编译调优'), ('M-MT-Collab', 'service-a', 'ServiceA 协作评审', '跨作者协作评审'), ('M-MH-Pipeline', 'service-b', 'ServiceB Pipeline', 'Pipeline 串联与资源合并'),
    ('M-MH-Qianchuan', 'service-b', 'ServiceB 千川', 'Qianchuan 推理优化'), ('M-MH-Processor', 'service-b', 'ServiceB Processor', 'Processor 重构与优化'), ('M-MH-PoolingH2', 'service-b', 'ServiceB Pooling H2', 'Pooling H2D 与延迟搬运'), ('M-MH-Overload', 'service-b', 'ServiceB 过载保护', '准入与过载保护'),
    ('M-MH-Review', 'service-b', 'ServiceB 评审与精简', '评审、精简与 CI 交割'), ('M-PL-Overload', 'pilot', 'Pilot 过载保护', 'Pilot 过载与超时保护'), ('M-SS-Core', 'serving-skills', 'Serving Skills 核心', 'Serving 通用技能治理'), ('M-ENV-Review', 'local-env', '环境评审与门禁', '审查流水线与门禁'),
    ('M-ENV-Ops', 'local-env', '环境运维与巡检', '本地运维、巡检与自动化'), ('M-ENV-Bridge', 'local-env', '环境IM桥接', 'IM桥接与消息投递'), ('M-ENV-Perf', 'local-env', '环境与性能工具', '性能实验与本地工具'),
]

def now_iso(): return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
def _abs(path): return os.path.abspath(os.path.expanduser(str(path)))
def _local_profile():
    try:
        with open(os.path.expanduser('~/.orca/local-profile.json'), 'r', encoding='utf-8') as fh: data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError): return {}
def orca_root(profile=None):
    env = (os.environ.get('ORCA_ROOT') or '').strip()
    if env: return _abs(env)
    data = _local_profile() if profile is None else profile
    root = data.get('orca_root') if isinstance(data, dict) else None
    return _abs(root.strip()) if isinstance(root, str) and root.strip() else _abs('~/.orca')
def default_db_path(profile=None):
    env = (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip()
    return _abs(env) if env else os.path.join(orca_root(profile), 'state', 'work_ledger.sqlite')
def resolve_owner_author(explicit=None, profile=None):
    if explicit and explicit.strip(): return explicit.strip()
    data = _local_profile() if profile is None else profile
    if isinstance(data, dict):
        val = data.get('owner_author')
        if isinstance(val, str) and val.strip(): return val.strip()
        ml = data.get('mr_ledger') if isinstance(data.get('mr_ledger'), dict) else {}
        val = ml.get('owner_author')
        if isinstance(val, str) and val.strip(): return val.strip()
        repos = ml.get('repos') if isinstance(ml.get('repos'), list) else []
        authors = sorted({r['author'].strip() for r in repos if isinstance(r, dict) and isinstance(r.get('author'), str) and r['author'].strip()})
        if len(authors) == 1: return authors[0]
    return DEFAULT_OWNER_AUTHOR
def _enum(name, value, allowed, nullable=False):
    if value is None and nullable: return None
    if value not in allowed: raise WorkLedgerError(f'invalid {name}: {value!r}; allowed={sorted(allowed)}')
    return value
def _bool01(name, value):
    if isinstance(value, bool) or value in (0, 1): return int(value)
    if isinstance(value, str) and value.strip().lower() in ('0', '1', 'true', 'false'):
        return int(value.strip().lower() in ('1', 'true'))
    raise WorkLedgerError(f'invalid {name}: {value!r}; expected 0 or 1')
def _int_pos(name, value, minimum=1):
    try: num = int(value)
    except (TypeError, ValueError): raise WorkLedgerError(f'invalid {name}: {value!r}; expected integer')
    if num < minimum: raise WorkLedgerError(f'invalid {name}: {value!r}; expected >= {minimum}')
    return num

def _ensure(conn):
    ver = conn.execute('PRAGMA user_version').fetchone()[0]
    if ver > SCHEMA_VERSION: raise SchemaVersionError(f'unsupported schema user_version={ver} > {SCHEMA_VERSION}; refusing operation')
    if ver != SCHEMA_VERSION: raise WorkLedgerError(f'database not initialized (user_version={ver}); run init first')
def _open(path, writable):
    conn = sqlite3.connect(path, isolation_level=None, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout=5000'); conn.execute('PRAGMA foreign_keys=ON')
        ver = conn.execute('PRAGMA user_version').fetchone()[0]
        if ver > SCHEMA_VERSION: raise SchemaVersionError(f'unsupported schema user_version={ver} > {SCHEMA_VERSION}; refusing operation')
        if writable:
            conn.execute('PRAGMA journal_mode=WAL'); os.chmod(path, 0o600)
        return conn
    except Exception:
        conn.close(); raise
def connect(db_path=None, writable=False):
    path = _abs(db_path or default_db_path())
    if not os.path.exists(path): raise WorkLedgerError(f'database not found: {path}')
    return _open(path, writable)
class tx:
    def __init__(self, conn, check=True): self.conn, self.check = conn, check
    def __enter__(self):
        if self.check: _ensure(self.conn)
        self.conn.execute('BEGIN IMMEDIATE'); return self.conn
    def __exit__(self, exc_type, exc, tb): self.conn.execute('ROLLBACK' if exc_type is not None else 'COMMIT'); return False
def init_db(db_path=None):
    path = _abs(db_path or default_db_path()); parent = os.path.dirname(path)
    if parent: os.makedirs(parent, exist_ok=True)
    conn = _open(path, True)
    try:
        with tx(conn, check=False):
            for stmt in SCHEMA_STATEMENTS: conn.execute(stmt)
            conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        return {'db': path, 'schema_version': SCHEMA_VERSION}
    finally: conn.close()
def _one(conn, sql, params=()):
    _ensure(conn); row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None
def _all(conn, sql, params=()):
    _ensure(conn); return [dict(r) for r in conn.execute(sql, params)]
def _insert(conn, table, data):
    cols = list(data)
    conn.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", [data[c] for c in cols])
def _update(conn, table, where, fields):
    if not fields: return 0
    return conn.execute(f"UPDATE {table} SET {','.join(f'{k}=?' for k in fields)} WHERE {' AND '.join(f'{k}=?' for k in where)}",
                        [*fields.values(), *where.values()]).rowcount
def _get(conn, table, key, key_col='id'):
    row = _one(conn, f'SELECT * FROM {table} WHERE {key_col}=?', (key,))
    if row is None: raise WorkLedgerError(f'{table} not found: {key!r}')
    return row
def _next_id(conn, table, prefix):
    best = 0
    for (existing,) in conn.execute(f'SELECT id FROM {table} WHERE id LIKE ?', (prefix + '%',)):
        suffix = existing[len(prefix):]
        if suffix.isdigit(): best = max(best, int(suffix))
    return f'{prefix}{best + 1:04d}'
def _select(conn, table, filters, order='id'):
    items = [(k, v) for k, v in filters if v is not None]
    cond = (' WHERE ' + ' AND '.join(f'{k}=?' for k, _ in items)) if items else ''
    return _all(conn, f'SELECT * FROM {table}{cond} ORDER BY {order}', [v for _, v in items])
def _check_fields(scope, fields, allowed):
    bad = set(fields) - set(allowed)
    if bad: raise WorkLedgerError(f'unsupported {scope} fields: {sorted(bad)}')
def _mut(conn, table, key, fields):
    with tx(conn):
        if not _update(conn, table, {'id': key}, dict(fields, updated_at=now_iso())): raise WorkLedgerError(f'{table} not found: {key!r}')
    return _get(conn, table, key)

def seed_db(db_path=None):
    conn = connect(db_path or default_db_path(), writable=True)
    try:
        now = now_iso()
        with tx(conn):
            for p in SEED_PROJECTS: conn.execute('INSERT OR IGNORE INTO projects(id,name,kind,description,created_at,updated_at) VALUES(?,?,?,?,?,?)', (*p, now, now))
            for m in SEED_MILESTONES: conn.execute('INSERT OR IGNORE INTO milestones(id,project_id,title,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)', (*m, 'open', now, now))
        return {t: _one(conn, f'SELECT COUNT(*) AS n FROM {t}')['n'] for t in ('projects', 'milestones')}
    finally: conn.close()
def project_add(conn, project_id, name, kind, description=''):
    _enum('project kind', kind, PROJECT_KINDS); now = now_iso()
    with tx(conn): _insert(conn, 'projects', {'id': project_id, 'name': name, 'kind': kind, 'description': description, 'created_at': now, 'updated_at': now})
    return _get(conn, 'projects', project_id)
def project_list(conn, kind=None):
    if kind is not None: _enum('project kind', kind, PROJECT_KINDS)
    return _select(conn, 'projects', [('kind', kind)])
MILESTONE_UPD = ('project_id', 'title', 'goal', 'status', 'target_date')
def milestone_add(conn, milestone_id, project_id, title, goal='', status='open', target_date=None):
    _enum('milestone status', status, MILESTONE_STATUSES); now = now_iso()
    with tx(conn): _insert(conn, 'milestones', {'id': milestone_id, 'project_id': project_id, 'title': title, 'goal': goal, 'status': status, 'target_date': target_date, 'created_at': now, 'updated_at': now})
    return _get(conn, 'milestones', milestone_id)
def milestone_update(conn, milestone_id, **fields):
    _check_fields('milestone', fields, MILESTONE_UPD)
    if 'status' in fields: _enum('milestone status', fields['status'], MILESTONE_STATUSES)
    return _mut(conn, 'milestones', milestone_id, fields)
def milestone_list(conn, project_id=None, status=None):
    if status is not None: _enum('milestone status', status, MILESTONE_STATUSES)
    return _select(conn, 'milestones', [('project_id', project_id), ('status', status)])
ISSUE_UPD = ('project_id', 'milestone_id', 'title', 'summary', 'status', 'remote_issue_ref', 'owner_card_item_id')
def issue_create(conn, project_id, title, milestone_id=None, summary='', status='open', remote_issue_ref=None, owner_card_item_id=None, issue_id=None):
    _enum('issue status', status, ISSUE_STATUSES)
    if status not in ('open', 'active'): raise WorkLedgerError('issue create status must be open or active; use issue close for done/canceled')
    now = now_iso()
    with tx(conn):
        iid = issue_id or _next_id(conn, 'issues', 'ISS-')
        _insert(conn, 'issues', {'id': iid, 'project_id': project_id, 'milestone_id': milestone_id, 'title': title, 'summary': summary, 'status': status, 'remote_issue_ref': remote_issue_ref, 'owner_card_item_id': owner_card_item_id, 'created_at': now, 'updated_at': now, 'closed_at': None})
    return _get(conn, 'issues', iid)
def issue_list(conn, project_id=None, milestone_id=None, status=None, owner_card_item_id=None):
    if status is not None: _enum('issue status', status, ISSUE_STATUSES)
    return _select(conn, 'issues', [('project_id', project_id), ('milestone_id', milestone_id), ('status', status), ('owner_card_item_id', owner_card_item_id)])
def issue_show(conn, issue_id):
    row = _get(conn, 'issues', issue_id)
    row['deps'] = _all(conn, 'SELECT * FROM issue_deps WHERE issue_id=? ORDER BY depends_on_id, dep_kind', (issue_id,))
    row['tickets'] = _all(conn, 'SELECT * FROM tickets WHERE issue_id=? ORDER BY seq, id', (issue_id,))
    row['acceptances'] = _all(conn, 'SELECT * FROM acceptances WHERE issue_id=? ORDER BY id', (issue_id,))
    row['mrs'] = _all(conn, 'SELECT im.*, m.state AS mr_state, m.title AS mr_title, m.head_sha AS mr_head_sha FROM issue_mrs im LEFT JOIN mrs m ON m.repo=im.mr_repo AND m.iid=im.mr_iid WHERE im.issue_id=? ORDER BY im.mr_repo, im.mr_iid', (issue_id,))
    return row
def issue_update(conn, issue_id, **fields):
    _check_fields('issue', fields, ISSUE_UPD)
    if 'status' in fields:
        if fields['status'] in ('done', 'canceled'): raise WorkLedgerError('issue status done/canceled is gated; use issue close with acceptance checks')
        _enum('issue status', fields['status'], ISSUE_STATUSES)
    changes = dict(fields)
    if changes.get('status') in ('open', 'active'): changes['closed_at'] = None
    return _mut(conn, 'issues', issue_id, changes)
def _append_audit(path, record):
    parent = os.path.dirname(path)
    if parent: os.makedirs(parent, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + '\n'); fh.flush(); os.fsync(fh.fileno())
def issue_close(conn, issue_id, status='done', force_waive=False, reason=None, audit_log=None):
    _enum('issue close status', status, frozenset(('done', 'canceled')))
    now = now_iso()
    with tx(conn):
        issue = _get(conn, 'issues', issue_id)
        if status == 'canceled':
            _update(conn, 'issues', {'id': issue_id}, {'status': 'canceled', 'closed_at': now, 'updated_at': now})
        else:
            unpassed = _all(conn, "SELECT id,kind,title,status,required FROM acceptances WHERE issue_id=? AND required=1 AND status NOT IN ('passed','waived') ORDER BY id", (issue_id,))
            clean_reason = str(reason or '').strip()
            if unpassed and (not force_waive or not clean_reason): raise AcceptanceGateError(issue_id, unpassed)
            evidence = audit = None
            if unpassed:
                evidence = 'force-waive: ' + clean_reason
                audit = {'ts': now, 'action': 'issue_close_force_waive', 'issue_id': issue_id, 'from_status': issue['status'], 'to_status': 'done', 'reason': clean_reason, 'waived_acceptance_ids': [a['id'] for a in unpassed], 'evidence_ref': evidence}
            for acc in unpassed: _update(conn, 'acceptances', {'id': acc['id']}, {'status': 'waived', 'evidence_ref': evidence, 'verified_at': now, 'updated_at': now})
            _update(conn, 'issues', {'id': issue_id}, {'status': 'done', 'closed_at': now, 'updated_at': now})
            if audit is not None: _append_audit(_abs(audit_log) if audit_log else os.path.join(orca_root(), 'state', 'work_ledger_audit.jsonl'), audit)
    return _get(conn, 'issues', issue_id)
def dep_add(conn, issue_id, depends_on_id, dep_kind, note=''):
    _enum('dep_kind', dep_kind, DEP_KINDS)
    if issue_id == depends_on_id: raise WorkLedgerError(f'self dependency rejected: issue_id == depends_on_id == {issue_id!r}')
    with tx(conn):
        _get(conn, 'issues', issue_id); _get(conn, 'issues', depends_on_id)
        if dep_kind == 'blocks':
            hit = conn.execute("WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT d.depends_on_id FROM issue_deps d JOIN chain c ON d.issue_id=c.id WHERE d.dep_kind='blocks') SELECT 1 FROM chain WHERE id=? LIMIT 1", (depends_on_id, issue_id)).fetchone()
            if hit is not None: raise WorkLedgerError(f'blocks dependency cycle rejected: {issue_id} -> {depends_on_id} forms a cycle')
        _insert(conn, 'issue_deps', {'issue_id': issue_id, 'depends_on_id': depends_on_id, 'dep_kind': dep_kind, 'note': note, 'created_at': now_iso()})
    return _one(conn, 'SELECT * FROM issue_deps WHERE issue_id=? AND depends_on_id=? AND dep_kind=?', (issue_id, depends_on_id, dep_kind))
def dep_remove(conn, issue_id, depends_on_id, dep_kind=None):
    if dep_kind is not None: _enum('dep_kind', dep_kind, DEP_KINDS)
    with tx(conn):
        cur = conn.execute('DELETE FROM issue_deps WHERE issue_id=? AND depends_on_id=?' + (' AND dep_kind=?' if dep_kind is not None else ''), (issue_id, depends_on_id, dep_kind) if dep_kind is not None else (issue_id, depends_on_id))
    return {'deleted': cur.rowcount}
def dep_list(conn, issue_id=None, depends_on_id=None):
    return _select(conn, 'issue_deps', [('issue_id', issue_id), ('depends_on_id', depends_on_id)], 'issue_id, depends_on_id, dep_kind')
def _ticket_wait(status, wait_kind):
    _enum('ticket status', status, TICKET_STATUSES)
    if status == 'waiting':
        if wait_kind is None: raise WorkLedgerError('ticket status=waiting requires wait_kind')
        return _enum('wait_kind', wait_kind, WAIT_KINDS)
    if wait_kind is not None: raise WorkLedgerError('wait_kind is only allowed when ticket status=waiting')
    return None
def ticket_create(conn, issue_id, from_bot, to_bot, title, status='working', wait_kind=None, wait_until=None, wait_reason=None, expected_scope='medium', orca_item_id=None, orca_chat_id=None, handoff_msg_id=None, latest_note='', ticket_id=None):
    wait_kind = _ticket_wait(status, wait_kind); _enum('expected_scope', expected_scope, EXPECTED_SCOPES)
    if status != 'waiting': wait_until = wait_reason = None
    now = now_iso()
    with tx(conn):
        _get(conn, 'issues', issue_id); tid = ticket_id or _next_id(conn, 'tickets', 'TKT-')
        seq = conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM tickets WHERE issue_id=?', (issue_id,)).fetchone()[0]
        _insert(conn, 'tickets', {'id': tid, 'issue_id': issue_id, 'seq': seq, 'from_bot': from_bot, 'to_bot': to_bot, 'title': title, 'status': status, 'wait_kind': wait_kind, 'wait_until': wait_until, 'wait_reason': wait_reason, 'expected_scope': expected_scope, 'orca_item_id': orca_item_id, 'orca_chat_id': orca_chat_id, 'handoff_msg_id': handoff_msg_id, 'latest_note': latest_note, 'created_at': now, 'updated_at': now, 'closed_at': now if status == 'closed' else None})
    return _get(conn, 'tickets', tid)
TICKET_UPD = ('from_bot', 'to_bot', 'title', 'status', 'wait_kind', 'wait_until', 'wait_reason', 'expected_scope', 'orca_item_id', 'orca_chat_id', 'handoff_msg_id', 'latest_note')
def ticket_update(conn, ticket_id, **fields):
    _check_fields('ticket', fields, TICKET_UPD)
    with tx(conn):
        cur = _get(conn, 'tickets', ticket_id); changes = dict(fields)
        if 'status' in changes: _enum('ticket status', changes['status'], TICKET_STATUSES)
        status = changes.get('status', cur['status'])
        if status == 'waiting': changes['wait_kind'] = _ticket_wait('waiting', changes.get('wait_kind', cur['wait_kind']))
        else:
            if changes.get('wait_kind') is not None: raise WorkLedgerError('wait_kind is only allowed when ticket status=waiting')
            changes.update(wait_kind=None, wait_until=None, wait_reason=None)
        if 'expected_scope' in changes: _enum('expected_scope', changes['expected_scope'], EXPECTED_SCOPES)
        changes['closed_at'] = (cur['closed_at'] or now_iso()) if status == 'closed' else None
        _update(conn, 'tickets', {'id': ticket_id}, dict(changes, updated_at=now_iso()))
    return _get(conn, 'tickets', ticket_id)
def ticket_close(conn, ticket_id, latest_note=None):
    cur = _get(conn, 'tickets', ticket_id)
    fields = {'status': 'closed', 'wait_kind': None, 'wait_until': None, 'wait_reason': None, 'closed_at': cur['closed_at'] or now_iso()}
    if latest_note is not None: fields['latest_note'] = latest_note
    return _mut(conn, 'tickets', ticket_id, fields)
def ticket_list(conn, issue_id=None, status=None, to_bot=None, from_bot=None):
    if status is not None: _enum('ticket status', status, TICKET_STATUSES)
    return _select(conn, 'tickets', [('issue_id', issue_id), ('status', status), ('to_bot', to_bot), ('from_bot', from_bot)], 'issue_id, seq, id')
def _validate_acceptance(kind, status, issue_id, milestone_id, required, mr_repo, mr_iid):
    _enum('acceptance kind', kind, ACCEPTANCE_KINDS); _enum('acceptance status', status, ACCEPTANCE_STATUSES)
    if (issue_id is not None) == (milestone_id is not None): raise WorkLedgerError('acceptance requires exactly one of issue_id or milestone_id')
    if (mr_repo is None) != (mr_iid is None): raise WorkLedgerError('mr_repo and mr_iid must be both set or both empty')
    if kind != 'mr_merge' and mr_repo is not None: raise WorkLedgerError('mr_repo/mr_iid are only allowed when acceptance kind=mr_merge')
    return _bool01('required', required)
def acceptance_add(conn, kind, title, issue_id=None, milestone_id=None, criteria='', status='pending', required=1, mr_repo=None, mr_iid=None, baseline_a=None, measured_b=None, metrics_json=None, evidence_ref=None, due_at=None, verified_at=None, acceptance_id=None):
    required = _validate_acceptance(kind, status, issue_id, milestone_id, required, mr_repo, mr_iid)
    if mr_iid is not None: mr_iid = _int_pos('mr_iid', mr_iid)
    now = now_iso()
    with tx(conn):
        aid = acceptance_id or _next_id(conn, 'acceptances', 'ACC-')
        _insert(conn, 'acceptances', {'id': aid, 'issue_id': issue_id, 'milestone_id': milestone_id, 'kind': kind, 'title': title, 'criteria': criteria, 'status': status, 'required': required, 'mr_repo': mr_repo, 'mr_iid': mr_iid, 'baseline_a': baseline_a, 'measured_b': measured_b, 'metrics_json': metrics_json, 'evidence_ref': evidence_ref, 'due_at': due_at, 'created_at': now, 'updated_at': now, 'verified_at': verified_at})
    return _get(conn, 'acceptances', aid)
ACCEPTANCE_UPD = ('issue_id', 'milestone_id', 'kind', 'title', 'criteria', 'status', 'required', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'verified_at')
def acceptance_update(conn, acceptance_id, **fields):
    _check_fields('acceptance', fields, ACCEPTANCE_UPD); cur = _get(conn, 'acceptances', acceptance_id)
    merged = {k: fields.get(k, cur[k]) for k in ('issue_id', 'milestone_id', 'kind', 'status', 'required', 'mr_repo', 'mr_iid')}
    req = _validate_acceptance(merged['kind'], merged['status'], merged['issue_id'], merged['milestone_id'], merged['required'], merged['mr_repo'], merged['mr_iid'])
    changes = dict(fields)
    if 'required' in changes: changes['required'] = req
    if changes.get('mr_iid') is not None: changes['mr_iid'] = _int_pos('mr_iid', changes['mr_iid'])
    return _mut(conn, 'acceptances', acceptance_id, changes)
def acceptance_list(conn, issue_id=None, milestone_id=None, status=None, kind=None):
    if status is not None: _enum('acceptance status', status, ACCEPTANCE_STATUSES)
    if kind is not None: _enum('acceptance kind', kind, ACCEPTANCE_KINDS)
    return _select(conn, 'acceptances', [('issue_id', issue_id), ('milestone_id', milestone_id), ('status', status), ('kind', kind)])
MR_FIELDS = ('head_sha', 'state', 'draft', 'author', 'title', 'merge_status', 'approval', 'ci_summary', 'unresolved_threads', 'updated_at', 'last_synced_at', 'source_branch', 'target_branch', 'reviewers', 'merged_at', 'files_changed', 'prod_added', 'prod_deleted', 'test_added', 'test_deleted')
MR_INT_FIELDS = ('unresolved_threads', 'files_changed', 'prod_added', 'prod_deleted', 'test_added', 'test_deleted')
def mr_upsert(conn, repo, iid, **fields):
    if not isinstance(repo, str) or not repo.strip(): raise WorkLedgerError('mr repo is required')
    iid = _int_pos('mr iid', iid); _check_fields('mr', fields, MR_FIELDS); changes = dict(fields)
    if 'state' in changes: _enum('mr state', changes['state'], MR_STATES)
    if 'draft' in changes: changes['draft'] = _bool01('mr draft', changes['draft'])
    for key in MR_INT_FIELDS:
        if key in changes: changes[key] = _int_pos(key, changes[key], 0)
    with tx(conn):
        exists = conn.execute('SELECT 1 FROM mrs WHERE repo=? AND iid=?', (repo, iid)).fetchone()
        if exists is None:
            row = {k: (None if k == 'merged_at' else '') for k in MR_FIELDS}
            row.update(state='open', draft=0, unresolved_threads=0, files_changed=0, prod_added=0, prod_deleted=0, test_added=0, test_deleted=0)
            row.update(changes, repo=repo, iid=iid); _insert(conn, 'mrs', row)
        elif changes: _update(conn, 'mrs', {'repo': repo, 'iid': iid}, changes)
    return _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
def mr_list(conn, repo=None, iid=None, state=None):
    if state is not None: _enum('mr state', state, MR_STATES)
    return _select(conn, 'mrs', [('repo', repo), ('iid', iid), ('state', state)], 'repo, iid')
def mr_link(conn, issue_id, mr_repo, mr_iid, relation='deliverable'):
    _enum('mr relation', relation, MR_RELATIONS); mr_iid = _int_pos('mr iid', mr_iid)
    with tx(conn):
        _get(conn, 'issues', issue_id)
        if conn.execute('SELECT 1 FROM mrs WHERE repo=? AND iid=?', (mr_repo, mr_iid)).fetchone() is None: raise WorkLedgerError(f'mr not found: {mr_repo}#{mr_iid}; run mr upsert first')
        conn.execute('INSERT INTO issue_mrs(issue_id,mr_repo,mr_iid,relation,created_at) VALUES(?,?,?,?,?) ON CONFLICT(issue_id,mr_repo,mr_iid) DO UPDATE SET relation=excluded.relation', (issue_id, mr_repo, mr_iid, relation, now_iso()))
    return _one(conn, 'SELECT * FROM issue_mrs WHERE issue_id=? AND mr_repo=? AND mr_iid=?', (issue_id, mr_repo, mr_iid))
def run_start(conn, ticket_id, bot_name, action, model, dispatch_id=None, review_level=None, effort=None, round_no=1, verdict='running', summary=None, metrics_json=None, run_id=None, started_at=None):
    _enum('worker action', action, WORKER_ACTIONS); _enum('review_level', review_level, REVIEW_LEVELS, nullable=True); _enum('run verdict', verdict, RUN_VERDICTS, nullable=True); round_no = _int_pos('round_no', round_no); now = now_iso()
    with tx(conn):
        _get(conn, 'tickets', ticket_id); rid = run_id or _next_id(conn, 'worker_runs', 'RUN-')
        _insert(conn, 'worker_runs', {'id': rid, 'ticket_id': ticket_id, 'dispatch_id': dispatch_id, 'bot_name': bot_name, 'action': action, 'review_level': review_level, 'model': model, 'effort': effort, 'round_no': round_no, 'verdict': verdict, 'summary': summary, 'metrics_json': metrics_json, 'started_at': started_at or now, 'finished_at': None})
    return _get(conn, 'worker_runs', rid)
def run_finish(conn, run_id, verdict, summary=None, metrics_json=None, finished_at=None):
    _enum('run verdict', verdict, RUN_VERDICTS); fields = {'verdict': verdict, 'finished_at': finished_at or now_iso()}
    if summary is not None: fields['summary'] = summary
    if metrics_json is not None: fields['metrics_json'] = metrics_json
    with tx(conn):
        if not _update(conn, 'worker_runs', {'id': run_id}, fields): raise WorkLedgerError(f'worker_runs not found: {run_id!r}')
    return _get(conn, 'worker_runs', run_id)
def run_list(conn, ticket_id=None, bot_name=None, verdict=None):
    if verdict is not None: _enum('run verdict', verdict, RUN_VERDICTS)
    return _select(conn, 'worker_runs', [('ticket_id', ticket_id), ('bot_name', bot_name), ('verdict', verdict)])
CURSOR_UPD = ('slot_key', 'seen_hash', 'owner_ack_sha', 'decided_note')
def cursor_set(conn, entity_type, entity_key, **fields):
    with tx(conn):
        _enum('entity_type', entity_type, BROADCAST_ENTITY_TYPES); _check_fields('cursor', fields, CURSOR_UPD)
        for key in ('slot_key', 'seen_hash'):
            if key in fields and fields[key] is None: raise WorkLedgerError(f'{key} cannot be NULL')
        cur = _one(conn, 'SELECT * FROM broadcast_cursors WHERE entity_type=? AND entity_key=?', (entity_type, entity_key)) or {'slot_key': '', 'seen_hash': '', 'owner_ack_sha': None, 'decided_note': None}
        row = {'entity_type': entity_type, 'entity_key': entity_key, 'updated_at': now_iso(), **{k: fields.get(k, cur[k]) for k in CURSOR_UPD}}
        conn.execute('INSERT INTO broadcast_cursors(entity_type,entity_key,slot_key,seen_hash,owner_ack_sha,decided_note,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(entity_type,entity_key) DO UPDATE SET slot_key=excluded.slot_key,seen_hash=excluded.seen_hash,owner_ack_sha=excluded.owner_ack_sha,decided_note=excluded.decided_note,updated_at=excluded.updated_at', (row['entity_type'], row['entity_key'], row['slot_key'], row['seen_hash'], row['owner_ack_sha'], row['decided_note'], row['updated_at']))
    return _one(conn, 'SELECT * FROM broadcast_cursors WHERE entity_type=? AND entity_key=?', (entity_type, entity_key))
def cursor_get(conn, entity_type, entity_key):
    _enum('entity_type', entity_type, BROADCAST_ENTITY_TYPES)
    return _one(conn, 'SELECT * FROM broadcast_cursors WHERE entity_type=? AND entity_key=?', (entity_type, entity_key))

# ---------- read-only migration preview ----------
TRACK_MAP = {
    'service-a-refactor': ('service-a', 'M-MT-Refactor'), 'service-a-diurnal': ('service-a', 'M-MT-Diurnal'), 'service-a-tag-rsi': ('service-a', 'M-MT-TagRSI'), 'service-a-sandbox-e2e': ('service-a', 'M-MT-Sandbox'),
    'service-a-ci-review': ('service-a', 'M-MT-CIReview'), 'service-a-snapshot-compile': ('service-a', 'M-MT-Snapshot'), 'service-a-collab': ('service-a', 'M-MT-Collab'), 'torch-pipeline': ('service-b', 'M-MH-Pipeline'),
    'torch-qianchuan': ('service-b', 'M-MH-Qianchuan'), 'torch-processor': ('service-b', 'M-MH-Processor'), 'torch-pooling-h2': ('service-b', 'M-MH-PoolingH2'), 'torch-service-b-overload': ('service-b', 'M-MH-Overload'),
    'torch-review': ('service-b', 'M-MH-Review'), 'erdos-pilot': ('pilot', 'M-PL-Overload'), 'serving-skills-core': ('serving-skills', 'M-SS-Core'), 'env-review': ('local-env', 'M-ENV-Review'),
    'env-ops': ('local-env', 'M-ENV-Ops'), 'env-bridge': ('local-env', 'M-ENV-Bridge'), 'env-perf': ('local-env', 'M-ENV-Perf'),
}
WORKSTREAM_MAP = {'service-a': ('service-a', None), 'torch': ('service-b', None), 'torch-qianchuan': ('service-b', 'M-MH-Qianchuan'), 'serving-skills': ('serving-skills', None), 'ops': ('local-env', None), 'local-env': ('local-env', None), 'erdos-pilot': ('pilot', None), 'pilot': ('pilot', None)}
REPO_MAP = {'org/service-a': ('service-a', None), 'org/torch': ('service-b', None), 'org/common_skills': ('serving-skills', None), 'org/erdos': ('pilot', None), 'org/pilot': ('pilot', None)}
COLLAB_MILESTONE_BY_REPO = {'org/service-a': 'M-MT-Collab', 'org/torch': 'M-MH-Review'}
ITEM_REF_RE = re.compile(r'(?<![A-Za-z0-9_])Item\s*#?(\d+)(?!\d)')
ITEM_ROLE_RE = re.compile(r'(?<![A-Za-z0-9_])(Planner|Lead|Utility)\s*Item\s*#?(\d+)(?!\d)')
def _stat_source(path):
    st = os.stat(path); return {'path': path, 'mtime_ns': st.st_mtime_ns, 'size': st.st_size}
def _sqlite_ro(path, label):
    if not os.path.isfile(path): raise WorkLedgerError(f'{label} not found: {path}')
    try: conn = sqlite3.connect('file:' + quote(_abs(path), safe='/') + '?mode=ro', uri=True, timeout=5)
    except sqlite3.Error as exc: raise WorkLedgerError(f'{label} cannot open read-only: {exc}')
    conn.row_factory = sqlite3.Row; conn.execute('PRAGMA query_only=ON'); conn.execute('PRAGMA busy_timeout=5000'); conn.execute('PRAGMA foreign_keys=ON'); return conn
def _require_columns(conn, table, columns, label):
    rows = conn.execute(f'PRAGMA table_info({table})').fetchall()
    if not rows: raise WorkLedgerError(f'{label}: missing table {table!r}')
    missing = sorted(set(columns) - {r[1] for r in rows})
    if missing: raise WorkLedgerError(f'{label}: unsupported schema for {table!r}, missing columns {missing}')
def _load_table(conn, table, cols, label, order=''):
    _require_columns(conn, table, cols, label)
    return [dict(r) for r in conn.execute(f"SELECT {','.join(cols)} FROM {table}" + (f' ORDER BY {order}' if order else ''))]
def _parse_json_list(text, label):
    if text is None or str(text).strip() == '': return []
    try: value = json.loads(text)
    except (TypeError, ValueError) as exc: raise WorkLedgerError(f'{label}: invalid JSON list: {exc}')
    if not isinstance(value, list): raise WorkLedgerError(f'{label}: expected JSON list, got {type(value).__name__}')
    return value
def _parse_repo_key(key, label):
    if isinstance(key, str) and '#' in key:
        repo, iid = key.rsplit('#', 1)
        if repo and iid.isdigit(): return repo
    raise WorkLedgerError(f'{label}: unsupported linked MR key {key!r}, expected repo#iid')
def _parse_iso(text):
    if not isinstance(text, str) or not text.strip(): return None
    raw = text.strip()
    try: dt = datetime.datetime.fromisoformat(raw[:-1] + '+00:00' if raw.endswith('Z') else raw)
    except ValueError: return None
    return dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt.astimezone(datetime.timezone.utc)
def _safe_output_path(path, label, sources, json_out=None, bots_dir=None):
    resolved = os.path.realpath(_abs(path))
    if path_within(resolved, PHYSICAL_TMP): raise WorkLedgerError(f'{label} refuses physical /tmp path: {path}')
    protected = set()
    for src in sources:
        rp = os.path.realpath(_abs(src)); protected.update((rp, rp + '-wal', rp + '-shm', rp + '.lock'))
    if bots_dir and path_within(resolved, os.path.realpath(_abs(bots_dir))): raise WorkLedgerError(f'{label} refuses path inside source bots-dir: {path}')
    if resolved in protected: raise WorkLedgerError(f'{label} refuses overwriting source path: {path}')
    if json_out is not None and resolved == os.path.realpath(_abs(json_out)): raise WorkLedgerError(f'{label} and json-out must be different paths: {path}')
    return _abs(path)
def _local_mapping(items, meta_by_num, repos):
    def first(field):
        for it in items:
            val = (meta_by_num.get(it['number'], {}).get(field) or '').strip()
            if val and val in TRACK_MAP: return TRACK_MAP[val]
        return None
    for field in ('track_override', 'track'):
        hit = first(field)
        if hit: return hit[0], hit[1], None
    for it in items:
        ws = (meta_by_num.get(it['number'], {}).get('workstream') or '').strip()
        if ws in WORKSTREAM_MAP: return WORKSTREAM_MAP[ws][0], WORKSTREAM_MAP[ws][1], None
    for repo in repos:
        if repo in REPO_MAP: return REPO_MAP[repo][0], REPO_MAP[repo][1], None
    meta = meta_by_num.get(items[0].get('number'), {})
    return 'misc', None, (f"unmapped: track_override={meta.get('track_override', '')!r} track={meta.get('track', '')!r} workstream={meta.get('workstream', '')!r} repos={sorted(set(repos))!r}")
def _item_mapping(item, meta, repos):
    for field in ('track_override', 'track'):
        val = (meta.get(field) or '').strip()
        if val in TRACK_MAP: return TRACK_MAP[val]
    ws = (meta.get('workstream') or '').strip()
    if ws in WORKSTREAM_MAP: return WORKSTREAM_MAP[ws]
    for repo in repos:
        if repo in REPO_MAP: return REPO_MAP[repo]
    return None
def _mapping_conflict(nums, active, meta_by_num, item_repos):
    def eff_track(n):
        meta = meta_by_num.get(n, {}); override = (meta.get('track_override') or '').strip(); track = (meta.get('track') or '').strip()
        if override and (override in TRACK_MAP or not track): return override
        return track
    eff = {n: eff_track(n) for n in nums}
    distinct = sorted({v for v in eff.values() if v})
    if len(distinct) == 1 and distinct[0] in TRACK_MAP: return None
    if not distinct or (len(distinct) == 1 and distinct[0] not in TRACK_MAP):
        ws_targets = {WORKSTREAM_MAP[(meta_by_num.get(n, {}).get('workstream') or '').strip()] for n in nums if (meta_by_num.get(n, {}).get('workstream') or '').strip() in WORKSTREAM_MAP}
        if len(ws_targets) <= 1:
            repo_targets = {REPO_MAP[r] for n in nums for r in item_repos.get(n, []) if r in REPO_MAP}
            if len(repo_targets) <= 1: return None
    evidence = []
    for n in nums:
        meta = meta_by_num.get(n, {}); mapped = _item_mapping(active[n], meta, item_repos.get(n, []))
        evidence.append({'item_id': n, 'track_override': meta.get('track_override', ''), 'track': meta.get('track', ''), 'effective_track': eff[n], 'workstream': meta.get('workstream', ''), 'linked_mr_repos': item_repos.get(n, []), 'mapped': {'project_id': mapped[0], 'milestone_id': mapped[1]} if mapped else None})
    return {'effective_tracks': distinct, 'items': evidence}
def _explicit_item_refs(active, n, bot_of):
    it = active[n]; accepted, unresolved = [], []
    for field in ('title', 'description', 'done_means'):
        text = str(it.get(field) or ''); role_spans = []; hits = []
        for m in ITEM_ROLE_RE.finditer(text):
            role_spans.append(m.span()); hits.append((m.start(), 'role', m))
        for m in ITEM_REF_RE.finditer(text):
            if any(lo <= m.start() and m.end() <= hi for lo, hi in role_spans): continue
            hits.append((m.start(), 'bare', m))
        for _, kind, m in sorted(hits, key=lambda x: x[0]):
            target = int(m.group(2) if kind == 'role' else m.group(1)); role = m.group(1) if kind == 'role' else None
            if target == n or target not in active or bot_of(n) == bot_of(target): continue
            if kind == 'role' and role != bot_of(target):
                unresolved.append({'from': n, 'to': target, 'field': field, 'match': m.group(0), 'reason': f'role_mismatch: {role}!={bot_of(target)}'}); continue
            if field == 'done_means':
                unresolved.append({'from': n, 'to': target, 'field': field, 'match': m.group(0), 'reason': 'done_means_not_identity'}); continue
            if field != 'title':
                unresolved.append({'from': n, 'to': target, 'field': field, 'match': m.group(0), 'reason': ('non_title_bare_ref' if kind == 'bare' else 'non_title_role_ref')}); continue
            accepted.append((target, field, m.group(0)))
    accepted_targets = {t for t, _, _ in accepted}
    unresolved = [u for u in unresolved if u['to'] not in accepted_targets]
    uniq, seen = [], set()
    for target, field, token in accepted:
        if target not in seen: seen.add(target); uniq.append((target, field, token))
    return uniq, unresolved
def _load_sources(paths):
    keys = ('mr_ledger_db', 'bot_items_db', 'improvement_json'); labels = {'mr_ledger_db': 'mr-ledger-db', 'bot_items_db': 'bot-items-db', 'improvement_json': 'improvement-json'}
    for k in keys:
        if not os.path.isfile(paths[k]): raise WorkLedgerError(f'{labels[k]} not found: {paths[k]}')
    before = {k: _stat_source(paths[k]) for k in keys}
    bi = _sqlite_ro(paths['bot_items_db'], 'bot-items-db')
    try: item_rows = _load_table(bi, 'items', ('number', 'uid', 'owner_bot_id', 'status', 'title', 'description', 'done_means'), 'bot-items-db', 'number')
    finally: bi.close()
    all_items = {}
    for row in item_rows:
        if row['status'] not in ACTIVE_ITEM_STATUSES and row['status'] not in CLOSED_ITEM_STATUSES: raise WorkLedgerError(f"bot-items-db: unsupported item status {row['status']!r} on item {row['number']}")
        all_items[row['number']] = row
    active_items = [all_items[n] for n in sorted(all_items) if all_items[n]['status'] in ACTIVE_ITEM_STATUSES]
    ml = _sqlite_ro(paths['mr_ledger_db'], 'mr-ledger-db')
    try:
        meta_rows = _load_table(ml, 'item_meta', ('item_id', 'bot', 'status', 'workstream', 'linked_mrs', 'track', 'track_override', 'wait_kind', 'wait_until'), 'mr-ledger-db')
        mr_rows = _load_table(ml, 'mrs', ('repo', 'iid', 'head_sha', 'state', 'draft', 'author', 'title', 'merge_status', 'approval', 'ci_summary', 'unresolved_threads', 'updated_at', 'last_synced_at', 'source_branch', 'target_branch', 'reviewers', 'merged_at', 'linked_item_ids'), 'mr-ledger-db', 'repo,iid')
    finally: ml.close()
    meta_by_num, meta_status_counts = {}, {}
    for row in meta_rows:
        meta_status_counts[row['status']] = meta_status_counts.get(row['status'], 0) + 1
        if row['item_id'] is not None:
            try: meta_by_num[int(row['item_id'])] = row
            except (TypeError, ValueError): raise WorkLedgerError(f"mr-ledger-db: unsupported item_meta.item_id {row['item_id']!r}")
    for row in mr_rows:
        if row['state'] not in MR_STATES: raise WorkLedgerError(f"mr-ledger-db: unsupported mr state {row['state']!r} on {row['repo']}#{row['iid']}")
    bots_dir = paths['bots_dir']
    if not os.path.isdir(bots_dir): raise WorkLedgerError(f'bots-dir not found: {bots_dir}')
    bot_files = sorted(p for p in [os.path.join(bots_dir, 'bot', 'bot.json')] + glob.glob(os.path.join(bots_dir, 'bot-*', 'bot.json')) if os.path.isfile(p))
    if not bot_files: raise WorkLedgerError(f'bots-dir has no bot/bot.json or bot-*/bot.json: {bots_dir}')
    bot_map = {}
    for bf in bot_files:
        try:
            with open(bf, 'r', encoding='utf-8') as fh: data = json.load(fh)
        except (OSError, ValueError) as exc: raise WorkLedgerError(f'bots-dir invalid bot.json {bf}: {exc}')
        if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not isinstance(data.get('name'), str): raise WorkLedgerError(f'bots-dir unsupported bot.json {bf}: need string id and name')
        if data['id'] in bot_map and bot_map[data['id']] != data['name']: raise WorkLedgerError(f'bots-dir duplicate bot id {data["id"]!r} with different names')
        bot_map[data['id']] = data['name']
    unknown_bots = sorted({it['owner_bot_id'] for it in active_items if it['owner_bot_id'] not in bot_map})
    imp_path = paths['improvement_json']
    if not os.path.isfile(imp_path): raise WorkLedgerError(f'improvement-json not found: {imp_path}')
    try:
        with open(imp_path, 'r', encoding='utf-8') as fh: imp_doc = json.load(fh)
    except (OSError, ValueError) as exc: raise WorkLedgerError(f'improvement-json invalid JSON: {exc}')
    if not isinstance(imp_doc, dict) or not isinstance(imp_doc.get('items'), list): raise WorkLedgerError('improvement-json unsupported schema: expected object with items list')
    imp_items = []
    for entry in imp_doc['items']:
        if not isinstance(entry, dict) or 'id' not in entry or 'stage' not in entry: raise WorkLedgerError('improvement-json unsupported item: missing id/stage')
        if entry['stage'] not in STAGE_MAP: raise WorkLedgerError(f'improvement-json unsupported stage: {entry["stage"]!r}')
        imp_items.append(entry)
    after = {k: _stat_source(paths[k]) for k in keys}
    sources = {k: {'path': before[k]['path'], 'before': before[k], 'after': after[k], 'unchanged': before[k]['mtime_ns'] == after[k]['mtime_ns'] and before[k]['size'] == after[k]['size']} for k in keys}
    return {'all_items': all_items, 'active_items': active_items, 'meta_by_num': meta_by_num, 'meta_rows': meta_rows, 'meta_status_counts': meta_status_counts, 'mr_rows': mr_rows, 'bot_map': bot_map, 'bot_files': bot_files, 'unknown_bots': unknown_bots, 'imp_items': imp_items, 'sources': sources}

def _build_chapter2(active_items, meta_by_num, bot_map):
    active = {it['number']: it for it in active_items}; linked, missing_meta = {}, []
    for it in active_items:
        n = it['number']; meta = meta_by_num.get(n)
        if meta is None: missing_meta.append(n); linked[n] = []
        else:
            raw = _parse_json_list(meta.get('linked_mrs'), f'mr-ledger-db item_meta.linked_mrs item={n}')
            for key in raw: _parse_repo_key(key, f'mr-ledger-db item_meta.linked_mrs item={n}')
            linked[n] = raw
    parent = {n: n for n in active}
    def find(x):
        while parent[x] != x: parent[x] = parent[parent[x]]; x = parent[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb: return False
        parent[max(ra, rb)] = min(ra, rb); return True
    def bot_of(n): return bot_map.get(active[n]['owner_bot_id'], f"unknown:{active[n]['owner_bot_id']}")
    item_repos = {n: sorted({_parse_repo_key(key, 'item_meta') for key in linked[n]}) for n in active}
    edges, mr_to_items, unresolved_refs = [], {}, []
    for n in sorted(active):
        for key in linked[n]: mr_to_items.setdefault(key, set()).add(n)
    for key in sorted(mr_to_items):
        nums = sorted(mr_to_items[key]); owners = sorted({bot_of(n) for n in nums})
        if len(owners) < 2: continue
        changed = False
        for n in nums[1:]: changed = union(nums[0], n) or changed
        edges.append({'type': 'shared_linked_mr', 'key': key, 'items': nums, 'bots': owners, 'merged': changed})
    for n in sorted(active):
        accepted, unresolved = _explicit_item_refs(active, n, bot_of)
        unresolved_refs.extend(unresolved)
        for target, field, token in accepted:
            merged = union(n, target)
            edges.append({'type': 'explicit_item_ref', 'from': n, 'to': target, 'bots': [bot_of(n), bot_of(target)], 'match': token, 'field': field, 'merged': merged})
    comps = {}
    for n in sorted(active): comps.setdefault(find(n), []).append(n)
    candidates, unmapped = [], []
    for idx, nums in enumerate(sorted(comps.values(), key=min), 1):
        nums = sorted(nums); roles = {'Planner': [], 'Lead': [], 'Utility': [], '其他': []}; other_bots = []
        for n in nums:
            name = bot_of(n)
            if name in ('Planner', 'Lead', 'Utility'): roles[name].append(n)
            else: roles['其他'].append(n); other_bots.append(name)
        primary_num = min(roles['Planner']) if roles['Planner'] else nums[0]
        linked_union = sorted({key for n in nums for key in linked[n]})
        repos = sorted({_parse_repo_key(key, 'item_meta') for key in linked_union})
        conflict = _mapping_conflict(nums, active, meta_by_num, item_repos)
        if conflict:
            project, milestone, reason = 'misc', None, f"mapping_conflict: effective_tracks={conflict['effective_tracks']}; manual review required"
        else:
            project, milestone, reason = _local_mapping([active[n] for n in nums], meta_by_num, repos)
        def meta_vals(field): return sorted({(meta_by_num.get(n, {}).get(field) or '').strip() for n in nums} - {''})
        raw_waits = meta_vals('wait_kind')
        wait_until = next((v for v in ((meta_by_num.get(n, {}).get('wait_until') or '').strip() for n in nums) if v), None)
        nums_set = set(nums)
        cand = {'candidate_id': f'CAND-{idx:03d}', 'orca_item_ids': nums, 'orca_item_ids_by_role': roles, 'other_bot_names': sorted(set(other_bots)), 'primary_item_id': primary_num, 'title': active[primary_num].get('title') or '', 'item_statuses': {str(n): active[n]['status'] for n in nums}, 'suggested_issue_status': 'active' if any(active[n]['status'] == 'working' for n in nums) else 'open', 'project_id': project, 'milestone_id': milestone, 'unmapped_reason': reason, 'mapping_conflict': conflict, 'workstreams': meta_vals('workstream'), 'tracks': meta_vals('track'), 'track_overrides': meta_vals('track_override'), 'linked_mrs': linked_union, 'wait_kinds': raw_waits, 'mapped_wait_kinds': sorted({WAIT_KIND_MAP[w] for w in raw_waits if w in WAIT_KIND_MAP}), 'unmapped_wait_kinds': sorted({w for w in raw_waits if w not in WAIT_KIND_MAP}), 'wait_until': wait_until, 'dedupe_keys': sorted({('shared_linked_mr:' + e['key']) if e['type'] == 'shared_linked_mr' else f"item_ref:{e['from']}->{e['to']}" for e in edges if set(e.get('items', [e.get('from'), e.get('to')])) <= nums_set})}
        candidates.append(cand)
        if reason: unmapped.append({'candidate_id': cand['candidate_id'], 'orca_item_ids': nums, 'unmapped_reason': reason})
    pdist, mdist = {}, {}
    for c in candidates:
        pdist[c['project_id']] = pdist.get(c['project_id'], 0) + 1; mid = c['milestone_id'] or '(none)'; mdist[mid] = mdist.get(mid, 0) + 1
    unresolved_refs.sort(key=lambda u: (u['from'], u['to'], u['field'], u['reason']))
    return {'active_item_count': len(active_items), 'candidate_issue_count': len(candidates), 'merged_item_count': len(active_items) - len(candidates), 'candidates': candidates, 'dedupe_edges': edges, 'unresolved_item_refs': unresolved_refs, 'unmapped': unmapped, 'project_distribution': dict(sorted(pdist.items())), 'milestone_distribution': dict(sorted(mdist.items())), 'missing_item_meta': sorted(missing_meta)}
def _build_chapter3(imp_items, all_items):
    stage_counts = {}
    for entry in imp_items: stage_counts[entry['stage']] = stage_counts.get(entry['stage'], 0) + 1
    def sort_key(entry):
        val = entry.get('id')
        return (0, int(val)) if isinstance(val, int) or (isinstance(val, str) and val.isdigit()) else (1, str(val))
    rows = []
    for entry in sorted(imp_items, key=sort_key):
        if entry['stage'] == 'verified': continue
        raw = entry.get('item_id'); number = None
        if isinstance(raw, int) and not isinstance(raw, bool): number = raw
        elif isinstance(raw, str) and raw.strip().isdigit(): number = int(raw.strip())
        status, cls = None, 'no_item'
        if number is not None:
            real = all_items.get(number)
            if real is None: cls = 'item_missing'
            else:
                status = real['status']
                cls = 'closed_detached' if status in CLOSED_ITEM_STATUSES else 'active'
        rows.append({'improvement_id': entry.get('id'), 'title': entry.get('title') or '', 'stage': entry['stage'], 'acceptance_kind': 'ab_eval', 'acceptance_status': STAGE_MAP[entry['stage']], 'item_id': raw, 'item_number': number, 'item_status': status, 'classification': cls, 'updated_at': entry.get('updated_at')})
    return {'total_improvements': len(imp_items), 'stage_counts': stage_counts, 'stage_map': STAGE_MAP, 'non_verified_count': len(rows), 'acceptances': rows, 'closed_detached': [r for r in rows if r['classification'] == 'closed_detached'], 'no_item': [r for r in rows if r['classification'] == 'no_item'], 'item_missing': [r for r in rows if r['classification'] == 'item_missing']}
def _build_chapter4(mr_rows, active_items, owner_author, generated_at):
    active_nums = {it['number'] for it in active_items}; parsed = {}
    for row in mr_rows:
        key = f"{row['repo']}#{row['iid']}"; norm = set()
        for val in _parse_json_list(row.get('linked_item_ids'), f'mr-ledger-db mrs.linked_item_ids {key}'):
            if isinstance(val, bool) or not isinstance(val, (int, str)): raise WorkLedgerError(f'mr-ledger-db mrs.linked_item_ids {key}: unsupported item id {val!r}')
            try: norm.add(int(val))
            except ValueError: raise WorkLedgerError(f'mr-ledger-db mrs.linked_item_ids {key}: unsupported item id {val!r}')
        parsed[key] = sorted(norm)
    collab, cleanup, recent, unknown_time = [], [], [], []
    open_rows = [r for r in mr_rows if r['state'] == 'open']; with_active = 0
    for row in open_rows:
        key = f"{row['repo']}#{row['iid']}"; linked = parsed[key]
        if any(n in active_nums for n in linked): with_active += 1; continue
        base = {'repo': row['repo'], 'iid': row['iid'], 'author': row['author'], 'updated_at': row['updated_at'], 'linked_item_ids': linked, 'title': row['title']}
        if row['author'] != owner_author:
            base.update(bucket='collaboration_review', suggested_milestone=COLLAB_MILESTONE_BY_REPO.get(row['repo']), reason='author != owner_author; collaboration review candidate'); collab.append(base); continue
        dt = _parse_iso(row['updated_at'])
        if dt is None:
            base.update(bucket='owner_time_unparseable', suggested_milestone=None, reason='owner author but updated_at unparseable; manual check'); unknown_time.append(base); continue
        age = round((generated_at - dt).total_seconds() / 86400.0, 2); base.update(age_days=age, suggested_milestone=None)
        if age > 30:
            base.update(bucket='owner_confirm_cleanup', reason='owner author, updated_at older than 30 days; Owner confirm cleanup (no active milestone)'); cleanup.append(base)
        else:
            base.update(bucket='owner_recent', reason='owner author, updated_at within 30 days; recent ownership', suggested_project=REPO_MAP.get(row['repo'], (None, None))[0]); recent.append(base)
    return {'owner_author': owner_author, 'threshold_days': 30, 'generated_at': generated_at.isoformat().replace('+00:00', 'Z'), 'open_mrs_total': len(open_rows), 'open_mrs_with_active_item': with_active, 'no_owner_open_total': len(collab) + len(cleanup) + len(recent) + len(unknown_time), 'collaboration': collab, 'owner_confirm_cleanup': cleanup, 'owner_recent': recent, 'owner_time_unparseable': unknown_time, 'counts': {'collaboration': len(collab), 'owner_confirm_cleanup': len(cleanup), 'owner_recent': len(recent), 'owner_time_unparseable': len(unknown_time)}}

def _render_preview(result):
    ch1, ch2, ch3, ch4 = result['chapter1'], result['chapter2'], result['chapter3'], result['chapter4']
    def js(x): return json.dumps(x, ensure_ascii=False, sort_keys=True)
    lines = ['# 统一工作台账 Stage 1 只读迁移预览', '', f"- 生成时间: {result['generated_at']}", f"- Schema: work_ledger schema_version={result['schema_version']} (migrate-dry-run; 未打开/未写入目标 work_ledger DB)", f"- owner_author: `{result['owner_author']}`", '', '## 1. 汇总与零污染', '']
    old = ch1['old_sources']
    lines.append(f"- 旧源统计: bot-items items total={old['bot_items']['total']} status={js(old['bot_items']['status_counts'])}; item_meta total={old['item_meta']['total']}; mrs total={old['mrs']['total']} state={js(old['mrs']['state_counts'])}; improvement total={old['improvement']['total']} stage={js(old['improvement']['stage_counts'])}")
    lines += [f"- 合并前活跃 Item→候选 Issue: active_items={ch1['active_item_count']} → candidate_issues={ch1['candidate_issue_count']} (merged_items={ch1['merged_item_count']})", f"- project 分布: {js(ch1['project_distribution'])}", f"- milestone 分布: {js(ch1['milestone_distribution'])}", f"- 零污染 zero_pollution={str(result['zero_pollution']).lower()}", '', '| 源 | path | before mtime_ns | before size | after mtime_ns | after size | unchanged |', '|---|---|---:|---:|---:|---:|---|']
    for key in ('mr_ledger_db', 'bot_items_db', 'improvement_json'):
        s = result['sources'][key]
        lines.append(f"| {key} | `{s['path']}` | {s['before']['mtime_ns']} | {s['before']['size']} | {s['after']['mtime_ns']} | {s['after']['size']} | {str(s['unchanged']).lower()} |")
    lines += ['', '## 2. 去重活跃 Issues', '', '- 权威来源: bot-items items.status in planned/working/waiting/needs_you；左连接 mr_item_ledger.item_meta。', '- 显式归并协议: 共享 linked_mrs 键；标题中的角色限定 `Planner/Lead/Utility Item #NNN`（角色必须等于目标 Item owner bot）；标题中的裸 Spec 协议 `Item NNN`。description/done_means 自由段落引用仅记录待核，不自动合并；多主题或映射冲突不强行归口。', f"- 候选 Issue 数: {ch2['candidate_issue_count']} (活跃 Item {ch2['active_item_count']} 个)", f"- project 分布: {js(ch2['project_distribution'])}", f"- milestone 分布: {js(ch2['milestone_distribution'])}", f"- 未命中映射(人工核对): {len(ch2['unmapped'])}", '']
    for c in ch2['candidates']:
        role_txt = '/'.join(f"{k}:{','.join(str(x) for x in v) if v else '-'}" for k, v in c['orca_item_ids_by_role'].items())
        lines += [f"### {c['candidate_id']} | {c['title']}", f"- orca_item_ids({role_txt}) | primary=#{c['primary_item_id']} | statuses={js(c['item_statuses'])} → {c['suggested_issue_status']}", f"- project=`{c['project_id']}` milestone=`{c['milestone_id']}` unmapped_reason={c['unmapped_reason'] or '-'}", f"- workstreams={c['workstreams']} tracks={c['tracks']} overrides={c['track_overrides']} linked_mrs={c['linked_mrs']}", f"- wait_kinds={c['wait_kinds']} mapped={c['mapped_wait_kinds']} unmapped={c['unmapped_wait_kinds']} wait_until={c['wait_until']}"]
        if c['mapping_conflict']: lines.append(f"- mapping_conflict={js(c['mapping_conflict'])}")
        if c['dedupe_keys']: lines.append(f"- dedupe_keys={c['dedupe_keys']}")
        lines.append('')
    if ch2['unmapped']:
        lines.append('### 未命中映射清单（project=misc 且无 milestone）')
        lines += [f"- {u['candidate_id']} items={u['orca_item_ids']}: {u['unmapped_reason']}" for u in ch2['unmapped']] + ['']
    if ch2['unresolved_item_refs']:
        lines.append('### 未确认/待核 Item 引用（不参与自动归并）')
        lines += [f"- from=#{u['from']} to=#{u['to']} field={u['field']} match={u['match']!r}: {u['reason']}" for u in ch2['unresolved_item_refs']] + ['']
    lines += ['## 3. 活跃 improvement → ab_eval acceptance', '', f"- improvement 总数={ch3['total_improvements']} stage分布={js(ch3['stage_counts'])}", f"- 非 verified 条数(实读)={ch3['non_verified_count']}；stage 映射 plan→pending, code/apply/ab→in_progress, verified→passed", f"- 已结案脱节={len(ch3['closed_detached'])} 条；无Item独立={len(ch3['no_item'])} 条；缺失Item={len(ch3['item_missing'])} 条", '', '| improvement_id | stage | acceptance_status | item_id | item_status | classification | title |', '|---:|---|---|---|---|---|---|']
    lines += [f"| {r['improvement_id']} | {r['stage']} | {r['acceptance_status']} | {r['item_id']} | {r['item_status'] or '-'} | {r['classification']} | {r['title']} |" for r in ch3['acceptances']]
    lines += ['', '## 4. 无主 Open MR', '', f"- state=open MR 总数={ch4['open_mrs_total']}，其中关联活跃 Item={ch4['open_mrs_with_active_item']}；无主 Open MR={ch4['no_owner_open_total']} (linked_item_ids 为空或全部关联 Item 非活跃)", f"- 分流: 协作评审(author!=owner)={ch4['counts']['collaboration']}, Owner确认清理(owner且>30天)={ch4['counts']['owner_confirm_cleanup']}, Owner近期归口(owner且<=30天)={ch4['counts']['owner_recent']}, 时间不可解析={ch4['counts']['owner_time_unparseable']}", '']
    for title, key in (('4.1 协作评审建议（author != owner_author）', 'collaboration'), ('4.2 Owner 确认清理（owner 且 updated_at >30 天，单列不混活跃 Milestone）', 'owner_confirm_cleanup'), ('4.3 Owner 近期归口（owner 且 updated_at <=30 天）', 'owner_recent'), ('4.4 时间不可解析（人工核对）', 'owner_time_unparseable')):
        rows = ch4[key]
        lines += [f"### {title} ({len(rows)})", '', '| repo | iid | author | updated_at | age_days | linked_item_ids | suggested_milestone | title |', '|---|---:|---|---|---:|---|---|---|']
        lines += [f"| {r['repo']} | {r['iid']} | {r['author']} | {r['updated_at']} | {r.get('age_days', '-')} | {r['linked_item_ids']} | {r.get('suggested_milestone') or '-'} | {r['title']} |" for r in rows] + ['']
    return '\n'.join(lines).rstrip() + '\n'
def _default_migration_sources(profile=None):
    root = orca_root(profile)
    return {'mr_ledger_db': os.path.join(root, 'state', 'mr_item_ledger.sqlite'), 'bot_items_db': os.path.join(root, 'bot-items.sqlite'), 'improvement_json': os.path.join(root, 'state', 'improvement_ledger.json'), 'bots_dir': os.path.join(root, 'bots')}
def _counts(values):
    out = {}
    for val in values: out[val] = out.get(val, 0) + 1
    return out
def migrate_dry_run(mr_ledger_db=None, bot_items_db=None, improvement_json=None, bots_dir=None, owner_author=None, out=None, json_out=None, profile=None):
    defaults = _default_migration_sources(profile)
    paths = {'mr_ledger_db': _abs(mr_ledger_db or defaults['mr_ledger_db']), 'bot_items_db': _abs(bot_items_db or defaults['bot_items_db']), 'improvement_json': _abs(improvement_json or defaults['improvement_json']), 'bots_dir': _abs(bots_dir or defaults['bots_dir'])}
    owner = resolve_owner_author(owner_author, profile); src_paths = [paths['mr_ledger_db'], paths['bot_items_db'], paths['improvement_json']]
    out_path = _safe_output_path(out or DEFAULT_PREVIEW_OUT, '--out', src_paths, json_out=json_out, bots_dir=paths['bots_dir'])
    json_path = _safe_output_path(json_out, '--json-out', src_paths, bots_dir=paths['bots_dir']) if json_out else None
    loaded = _load_sources(paths); generated_at = datetime.datetime.now(datetime.timezone.utc)
    chapter2 = _build_chapter2(loaded['active_items'], loaded['meta_by_num'], loaded['bot_map'])
    chapter3 = _build_chapter3(loaded['imp_items'], loaded['all_items'])
    chapter4 = _build_chapter4(loaded['mr_rows'], loaded['active_items'], owner, generated_at)
    meta_diffs = [{'item_id': it['number'], 'bot_items_status': it['status'], 'meta_status': loaded['meta_by_num'][it['number']].get('status')} for it in loaded['active_items'] if loaded['meta_by_num'].get(it['number']) is not None and loaded['meta_by_num'][it['number']].get('status') != it['status']]
    old_sources = {'bot_items': {'total': len(loaded['all_items']), 'active_count': len(loaded['active_items']), 'status_counts': dict(sorted(_counts(it['status'] for it in loaded['all_items'].values()).items()))}, 'item_meta': {'total': len(loaded['meta_rows']), 'status_counts': dict(sorted(loaded['meta_status_counts'].items()))}, 'mrs': {'total': len(loaded['mr_rows']), 'state_counts': dict(sorted(_counts(r['state'] for r in loaded['mr_rows']).items()))}, 'improvement': {'total': len(loaded['imp_items']), 'stage_counts': dict(sorted(_counts(e['stage'] for e in loaded['imp_items']).items()))}}
    result = {'tool': 'work_ledger', 'mode': 'migrate-dry-run', 'schema_version': SCHEMA_VERSION, 'generated_at': generated_at.strftime('%Y-%m-%dT%H:%M:%SZ'), 'target_db_opened': False, 'owner_author': owner, 'sources': loaded['sources'], 'zero_pollution': all(s['unchanged'] for s in loaded['sources'].values()), 'bots': {'dir': paths['bots_dir'], 'bot_count': len(loaded['bot_map']), 'bot_map': dict(sorted(loaded['bot_map'].items())), 'unknown_active_owner_ids': loaded['unknown_bots']}, 'chapter1': {'old_sources': old_sources, 'active_item_count': chapter2['active_item_count'], 'candidate_issue_count': chapter2['candidate_issue_count'], 'merged_item_count': chapter2['merged_item_count'], 'project_distribution': chapter2['project_distribution'], 'milestone_distribution': chapter2['milestone_distribution'], 'missing_item_meta': chapter2['missing_item_meta'], 'meta_status_differences': meta_diffs}, 'chapter2': chapter2, 'chapter3': chapter3, 'chapter4': chapter4, 'outputs': {'markdown': out_path, 'json': json_path}}
    atomic_write_bytes(out_path, _render_preview(result).encode('utf-8'))
    if json_path: atomic_write_bytes(json_path, (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return result

# ---------- CLI ----------
def _add_common(parser, suppress=False):
    parser.add_argument('--db', default=argparse.SUPPRESS if suppress else None, help='work_ledger SQLite path override')
    parser.add_argument('--json', action='store_true', default=argparse.SUPPRESS if suppress else False)
def _arg(parser, *flags, req=False, **kw):
    parser.add_argument(*flags, dest=kw.pop('dest', None) or flags[0].lstrip('-').replace('-', '_'), required=req, **kw)
def _opt(parser, flag, dest=None, typ=str):
    parser.add_argument(flag, dest=dest or flag.lstrip('-').replace('-', '_'), type=typ, default=argparse.SUPPRESS)
def _opts(parser, *specs):
    for sp in specs:
        if isinstance(sp, str): _opt(parser, sp)
        elif len(sp) == 2: _opt(parser, sp[0], sp[1])
        else: _opt(parser, sp[0], sp[1], sp[2])
def _add_null(parser):
    parser.add_argument('--null', dest='_null_fields', action='append', default=argparse.SUPPRESS, metavar='FIELD', help='set a nullable FIELD to SQL NULL (repeatable)')
def _db_conn(args, writable):
    path = _abs(args.db or default_db_path())
    if not os.path.exists(path): raise WorkLedgerError(f'database not found: {path}; run init first')
    return connect(path, writable=writable)
def _run(args, writable, fn):
    conn = _db_conn(args, writable)
    try: return fn(conn)
    finally: conn.close()
def _fields(args, allowed, nullable=()):
    vals = vars(args); out = {k: vals[k] for k in allowed if k in vals and vals[k] is not None}
    for key in vals.get('_null_fields', ()):
        if key not in nullable: raise WorkLedgerError(f'field {key!r} is not nullable for this command; nullable={sorted(nullable)}')
        if key in vals and vals[key] is not None: raise WorkLedgerError(f'conflicting value and --null for field {key!r}')
        out[key] = None
    return out
def _bind(q, writable, fn, *keys, fields=(), nullable=()):
    q.set_defaults(fn=lambda a: _run(a, writable, lambda c: fn(c, *[getattr(a, k) for k in keys], **_fields(a, fields, nullable))))
def _emit(args, data):
    print(json.dumps(data, ensure_ascii=False, indent=2 if getattr(args, 'json', False) else None))
def _build_cli():
    parser = argparse.ArgumentParser(prog='work_ledger.py', description='Unified work ledger Stage 1')
    _add_common(parser); parser.add_argument('--version', action='version', version=str(SCHEMA_VERSION))
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init'); _add_common(p, True); p.set_defaults(fn=lambda a: init_db(a.db))
    p = sub.add_parser('seed'); _add_common(p, True); p.set_defaults(fn=lambda a: seed_db(a.db))
    p = sub.add_parser('project'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--id', req=True, dest='project_id'); _arg(q, '--name', req=True); _arg(q, '--kind', req=True); _arg(q, '--description', default=''); _bind(q, True, project_add, 'project_id', 'name', 'kind', 'description')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--kind'); _bind(q, False, project_list, 'kind')
    p = sub.add_parser('milestone'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--id', req=True, dest='milestone_id'); _arg(q, '--project', req=True, dest='project_id'); _arg(q, '--title', req=True); _arg(q, '--goal', default=''); _arg(q, '--status', default='open'); _arg(q, '--target-date'); _bind(q, True, milestone_add, 'milestone_id', 'project_id', 'title', 'goal', 'status', 'target_date')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--project', dest='project_id'); _arg(q, '--status'); _bind(q, False, milestone_list, 'project_id', 'status')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, ('--project', 'project_id'), '--title', '--goal', '--status', '--target-date'); _add_null(q); _bind(q, True, milestone_update, 'id', fields=MILESTONE_UPD, nullable=('target_date',))
    p = sub.add_parser('issue'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('create'); _add_common(q, True); _arg(q, '--project', req=True, dest='project_id'); _arg(q, '--title', req=True); _arg(q, '--milestone', dest='milestone_id'); _arg(q, '--summary', default=''); _arg(q, '--status', default='open'); _arg(q, '--remote-issue-ref'); _arg(q, '--owner-card-item-id', type=int); _arg(q, '--id', dest='issue_id'); _bind(q, True, issue_create, 'project_id', 'title', 'milestone_id', 'summary', 'status', 'remote_issue_ref', 'owner_card_item_id', 'issue_id')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--project', dest='project_id'); _arg(q, '--milestone', dest='milestone_id'); _arg(q, '--status'); _arg(q, '--owner-card-item-id', type=int); _bind(q, False, issue_list, 'project_id', 'milestone_id', 'status', 'owner_card_item_id')
    q = ps.add_parser('show'); _add_common(q, True); q.add_argument('id'); _bind(q, False, issue_show, 'id')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, ('--project', 'project_id'), ('--milestone', 'milestone_id'), '--title', '--summary', '--status', '--remote-issue-ref', ('--owner-card-item-id', 'owner_card_item_id', int)); _add_null(q); _bind(q, True, issue_update, 'id', fields=ISSUE_UPD, nullable=('milestone_id', 'remote_issue_ref', 'owner_card_item_id'))
    q = ps.add_parser('close'); _add_common(q, True); q.add_argument('id'); _arg(q, '--status', choices=['done', 'canceled'], default='done'); _arg(q, '--force-waive', action='store_true'); _arg(q, '--reason'); _arg(q, '--audit-log'); _bind(q, True, issue_close, 'id', 'status', 'force_waive', 'reason', 'audit_log')
    p = sub.add_parser('dep'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', req=True, dest='depends_on_id'); _arg(q, '--kind', req=True, dest='dep_kind'); _arg(q, '--note', default=''); _bind(q, True, dep_add, 'issue_id', 'depends_on_id', 'dep_kind', 'note')
    q = ps.add_parser('remove'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', req=True, dest='depends_on_id'); _arg(q, '--kind', dest='dep_kind'); _bind(q, True, dep_remove, 'issue_id', 'depends_on_id', 'dep_kind')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', dest='depends_on_id'); _bind(q, False, dep_list, 'issue_id', 'depends_on_id')
    p = sub.add_parser('ticket'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('create'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--from-bot', '--from', req=True, dest='from_bot'); _arg(q, '--to-bot', '--to', req=True, dest='to_bot'); _arg(q, '--title', req=True); _arg(q, '--status', default='working'); _arg(q, '--wait-kind'); _arg(q, '--wait-until'); _arg(q, '--wait-reason'); _arg(q, '--expected-scope', default='medium'); _arg(q, '--orca-item-id', type=int); _arg(q, '--orca-chat-id'); _arg(q, '--handoff-msg-id'); _arg(q, '--latest-note', default=''); _arg(q, '--id', dest='ticket_id'); _bind(q, True, ticket_create, 'issue_id', 'from_bot', 'to_bot', 'title', 'status', 'wait_kind', 'wait_until', 'wait_reason', 'expected_scope', 'orca_item_id', 'orca_chat_id', 'handoff_msg_id', 'latest_note', 'ticket_id')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--status'); _arg(q, '--to-bot'); _arg(q, '--from-bot'); _bind(q, False, ticket_list, 'issue_id', 'status', 'to_bot', 'from_bot')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, '--from-bot', '--to-bot', '--title', '--status', '--wait-kind', '--wait-until', '--wait-reason', '--expected-scope', ('--orca-item-id', 'orca_item_id', int), '--orca-chat-id', '--handoff-msg-id', '--latest-note'); _add_null(q); _bind(q, True, ticket_update, 'id', fields=TICKET_UPD, nullable=('wait_kind', 'wait_until', 'wait_reason', 'orca_item_id', 'orca_chat_id', 'handoff_msg_id'))
    q = ps.add_parser('close'); _add_common(q, True); q.add_argument('id'); _arg(q, '--latest-note'); _bind(q, True, ticket_close, 'id', 'latest_note')
    p = sub.add_parser('acceptance'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--kind', req=True); _arg(q, '--title', req=True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--milestone', '--milestone-id', dest='milestone_id'); _arg(q, '--criteria', default=''); _arg(q, '--status', default='pending'); _arg(q, '--required', default='1'); _arg(q, '--mr-repo'); _arg(q, '--mr-iid', type=int); _arg(q, '--baseline-a'); _arg(q, '--measured-b'); _arg(q, '--metrics-json'); _arg(q, '--evidence-ref'); _arg(q, '--due-at'); _arg(q, '--verified-at'); _arg(q, '--id', dest='acceptance_id'); _bind(q, True, acceptance_add, 'kind', 'title', 'issue_id', 'milestone_id', 'criteria', 'status', 'required', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'verified_at', 'acceptance_id')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--milestone', '--milestone-id', dest='milestone_id'); _arg(q, '--status'); _arg(q, '--kind'); _bind(q, False, acceptance_list, 'issue_id', 'milestone_id', 'status', 'kind')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, ('--issue', 'issue_id'), ('--milestone', 'milestone_id'), '--kind', '--title', '--criteria', '--status', '--required', '--mr-repo', ('--mr-iid', 'mr_iid', int), '--baseline-a', '--measured-b', '--metrics-json', '--evidence-ref', '--due-at', '--verified-at'); _add_null(q); _bind(q, True, acceptance_update, 'id', fields=ACCEPTANCE_UPD, nullable=('issue_id', 'milestone_id', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'verified_at'))
    p = sub.add_parser('mr'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('upsert'); _add_common(q, True); _arg(q, '--repo', req=True); _arg(q, '--iid', type=int, req=True); _opts(q, ('--head-sha', 'head_sha'), '--state', '--draft', '--author', '--title', ('--merge-status', 'merge_status'), '--approval', ('--ci-summary', 'ci_summary'), ('--unresolved-threads', 'unresolved_threads', int), ('--updated-at', 'updated_at'), ('--last-synced-at', 'last_synced_at'), ('--source-branch', 'source_branch'), ('--target-branch', 'target_branch'), '--reviewers', ('--merged-at', 'merged_at'), ('--files-changed', 'files_changed', int), ('--prod-added', 'prod_added', int), ('--prod-deleted', 'prod_deleted', int), ('--test-added', 'test_added', int), ('--test-deleted', 'test_deleted', int)); _add_null(q); q.set_defaults(fn=lambda a: _run(a, True, lambda c: mr_upsert(c, a.repo, a.iid, **_fields(a, MR_FIELDS, ('merged_at',)))))
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--repo'); _arg(q, '--iid', type=int); _arg(q, '--state'); _bind(q, False, mr_list, 'repo', 'iid', 'state')
    q = ps.add_parser('link'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--repo', req=True, dest='mr_repo'); _arg(q, '--iid', type=int, req=True, dest='mr_iid'); _arg(q, '--relation', default='deliverable'); _bind(q, True, mr_link, 'issue_id', 'mr_repo', 'mr_iid', 'relation')
    p = sub.add_parser('run'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('start'); _add_common(q, True); _arg(q, '--ticket', '--ticket-id', req=True, dest='ticket_id'); _arg(q, '--bot-name', '--bot', req=True, dest='bot_name'); _arg(q, '--action', req=True); _arg(q, '--model', req=True); _arg(q, '--dispatch-id'); _arg(q, '--review-level'); _arg(q, '--effort'); _arg(q, '--round-no', type=int, default=1); _arg(q, '--verdict', default='running'); _arg(q, '--summary'); _arg(q, '--metrics-json'); _arg(q, '--id', dest='run_id'); _arg(q, '--started-at'); _bind(q, True, run_start, 'ticket_id', 'bot_name', 'action', 'model', 'dispatch_id', 'review_level', 'effort', 'round_no', 'verdict', 'summary', 'metrics_json', 'run_id', 'started_at')
    q = ps.add_parser('finish'); _add_common(q, True); q.add_argument('id'); _arg(q, '--verdict', req=True); _arg(q, '--summary'); _arg(q, '--metrics-json'); _arg(q, '--finished-at'); _bind(q, True, run_finish, 'id', 'verdict', 'summary', 'metrics_json', 'finished_at')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--ticket', '--ticket-id', dest='ticket_id'); _arg(q, '--bot-name'); _arg(q, '--verdict'); _bind(q, False, run_list, 'ticket_id', 'bot_name', 'verdict')
    p = sub.add_parser('cursor'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('set'); _add_common(q, True); _arg(q, '--entity-type', '--type', req=True, dest='entity_type'); _arg(q, '--entity-key', '--key', req=True, dest='entity_key'); _opts(q, ('--slot-key', 'slot_key'), ('--seen-hash', 'seen_hash'), ('--owner-ack-sha', 'owner_ack_sha'), ('--decided-note', 'decided_note')); _add_null(q); _bind(q, True, cursor_set, 'entity_type', 'entity_key', fields=CURSOR_UPD, nullable=('owner_ack_sha', 'decided_note'))
    q = ps.add_parser('get'); _add_common(q, True); _arg(q, '--entity-type', '--type', req=True, dest='entity_type'); _arg(q, '--entity-key', '--key', req=True, dest='entity_key'); _bind(q, False, cursor_get, 'entity_type', 'entity_key')
    q = sub.add_parser('migrate-dry-run'); _add_common(q, True); _arg(q, '--mr-ledger-db'); _arg(q, '--bot-items-db'); _arg(q, '--improvement-json'); _arg(q, '--bots-dir'); _arg(q, '--owner-author'); _arg(q, '--out'); _arg(q, '--json-out'); q.set_defaults(fn=_cmd_migrate)
    return parser
def _cmd_migrate(args):
    result = migrate_dry_run(mr_ledger_db=args.mr_ledger_db, bot_items_db=args.bot_items_db, improvement_json=args.improvement_json, bots_dir=args.bots_dir, owner_author=args.owner_author, out=args.out or DEFAULT_PREVIEW_OUT, json_out=args.json_out)
    if getattr(args, 'json', False): print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"preview: {result['outputs']['markdown']}")
        if result['outputs'].get('json'): print(f"json: {result['outputs']['json']}")
    return 0

def main(argv=None):
    args = _build_cli().parse_args(argv)
    try:
        result = args.fn(args)
        if getattr(args, 'cmd', None) != 'migrate-dry-run': _emit(args, result)
        return 0
    except AcceptanceGateError as exc:
        if getattr(args, 'json', False): print(json.dumps(exc.payload(), ensure_ascii=False, indent=2))
        else:
            print(f'ERROR: {exc}', file=sys.stderr)
            for acc in exc.details.get('unpassed_acceptances', []): print(json.dumps(acc, ensure_ascii=False), file=sys.stderr)
        return 2
    except (WorkLedgerError, sqlite3.Error, OSError, ValueError) as exc:
        payload = exc.payload() if isinstance(exc, WorkLedgerError) else {'error': str(exc), 'error_type': type(exc).__name__}
        if getattr(args, 'json', False): print(json.dumps(payload, ensure_ascii=False, indent=2))
        else: print(f'ERROR: {exc}', file=sys.stderr)
        return 2

if __name__ == '__main__':
    sys.exit(main())
