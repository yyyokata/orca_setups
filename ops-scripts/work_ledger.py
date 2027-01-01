#!/usr/bin/env python3
"""Unified work ledger Stage 2: protocols SSOT, v2 schema, 4 write channels, anchors, rehome, ingest, migrate (stdlib only)."""
import os
import re
import sys
import time
try: import _sqlite3 as sqlite3
except ImportError: import sqlite3
try: import _json as _fastjson
except ImportError: _fastjson = None
class _LazyJson:
    def __getattr__(self, name):
        import json as _m
        globals()['json'] = _m
        return getattr(_m, name)
json = _LazyJson()
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path: sys.path.insert(0, _HERE)
from common import protocols
sys.dont_write_bytecode = True
SCHEMA_VERSION = 3
DEFAULT_PREVIEW_OUT = os.path.expanduser('~/Workspace/.tmp/work_ledger_migrate_preview.md')
DEFAULT_OWNER_AUTHOR = 'your-username'
PHYSICAL_TMP = '/tmp'
def _fs(*values): return frozenset(values)
PROJECT_KINDS = protocols.PROJECT_KINDS
MILESTONE_STATUSES = protocols.MILESTONE_STATUSES
ISSUE_STATUSES = protocols.ISSUE_STATUSES
DEP_KINDS = protocols.DEP_KINDS
TICKET_STATUSES = protocols.TICKET_STATUSES
EXPECTED_SCOPES = protocols.SCOPE_KINDS
WAIT_KINDS = protocols.WAIT_KINDS
ACCEPTANCE_KINDS = protocols.ACCEPTANCE_KINDS
ACCEPTANCE_STATUSES = protocols.ACCEPTANCE_STATUSES
MR_STATES = protocols.MR_STATES
MR_RELATIONS = protocols.MR_RELATIONS
WORKER_ACTIONS = protocols.ACTION_KINDS
REVIEW_LEVELS = protocols.REVIEW_KINDS
REVIEW_ROUNDS = protocols.REVIEW_ROUNDS
RUN_VERDICTS = protocols.RUN_VERDICTS
REVIEW_STAGES = protocols.REVIEW_STAGES
TEST_ENVS = protocols.TEST_ENVS
SMOKE_EXEMPT_REASONS = protocols.SMOKE_EXEMPT_REASONS
TRIAGE_ERROR_TYPES = protocols.TRIAGE_ERROR_TYPES
BROADCAST_ENTITY_TYPES = protocols.BROADCAST_ENTITY_TYPES
AUTHOR_ROLES = protocols.AUTHOR_ROLES
BRIDGE_STATES = protocols.BRIDGE_STATES
ESCALATE_TARGETS = protocols.ESCALATE_TARGETS
BOT_ROUTE_TARGETS = protocols.BOT_ROUTE_TARGETS
SYSTEM_FROM_HANDLES = protocols.SYSTEM_FROM_HANDLES
ACTIVE_ITEM_STATUSES = _fs('planned', 'working', 'waiting', 'needs_you')
CLOSED_ITEM_STATUSES = _fs('done', 'canceled')
STAGE_MAP = {'plan': 'pending', 'code': 'in_progress', 'apply': 'in_progress', 'ab': 'in_progress', 'verified': 'passed'}
SYSTEM_SCRIPT_WHITELIST = {
    'orca-daemons-ensure.sh': 'orca_daemons_ensure',
    'cron_cleanup_chats.py': 'cron_cleanup_chats',
    'cron_canary_gate.py': 'cron_canary_gate',
    'ci_watch.py': 'ci_watch_poll',
    'cron_daily_stage1.py': 'cron_daily_stage1',
    'cron_health_patrol.py': 'cron_health_patrol',
    'cron_service-a_patrol_gate.py': 'cron_service-a_patrol_gate',
    'cron_sync_setups.py': 'cron_sync_setups',
    'cron_cleanup_worktrees.py': 'cron_cleanup_worktrees',
    'cron_weekly_retro_stage1.py': 'cron_weekly_retro_stage1',
    'cron_effectiveness_audit.py': 'cron_effectiveness_audit',
}
SYSTEM_HANDLE_LABELS = {
    'orca:items': 'orca_items', 'orca:background-tasks': 'orca_background_tasks',
    'chat-bridge': 'chat_bridge_status', 'ci-watcher': 'ci_watch_poll',
    'orca:side-chat': 'orca_side_chat', 'cron-health-patrol': 'cron_health_patrol',
    'cron-cleanup-gate': 'cron_cleanup_chats', 'cron-effectiveness-audit': 'cron_effectiveness_audit',
    'cron-canary-gate': 'cron_canary_gate', 'cron-daily-stage1': 'cron_daily_stage1',
}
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
    f"CREATE TABLE IF NOT EXISTS issues (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT, milestone_id TEXT REFERENCES milestones(id) ON DELETE RESTRICT, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ({_in(ISSUE_STATUSES)})), remote_issue_ref TEXT, owner_card_item_id INTEGER, rehome_candidate INTEGER NOT NULL DEFAULT 0 CHECK (rehome_candidate IN (0, 1)), rehome_status TEXT CHECK (rehome_status IS NULL OR rehome_status IN ('pending', 'done')), rehomed_to TEXT, rehomed_at TEXT, reopen_count INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT)",
    f"CREATE TABLE IF NOT EXISTS issue_deps (issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, depends_on_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, dep_kind TEXT NOT NULL CHECK (dep_kind IN ({_in(DEP_KINDS)})), note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, PRIMARY KEY (issue_id, depends_on_id, dep_kind), CHECK (issue_id != depends_on_id))",
    f"CREATE TABLE IF NOT EXISTS mrs (repo TEXT NOT NULL, iid INTEGER NOT NULL, head_sha TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ({_in(MR_STATES)})), draft INTEGER NOT NULL DEFAULT 0 CHECK (draft IN (0, 1)), author TEXT NOT NULL DEFAULT '', author_role TEXT NOT NULL DEFAULT 'owner' CHECK (author_role IN ({_in(AUTHOR_ROLES)})), title TEXT NOT NULL DEFAULT '', merge_status TEXT NOT NULL DEFAULT '', approval TEXT NOT NULL DEFAULT '', ci_summary TEXT NOT NULL DEFAULT '', unresolved_threads INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '', last_synced_at TEXT NOT NULL DEFAULT '', source_branch TEXT NOT NULL DEFAULT '', target_branch TEXT NOT NULL DEFAULT '', reviewers TEXT NOT NULL DEFAULT '', merged_at TEXT, files_changed INTEGER NOT NULL DEFAULT 0, prod_added INTEGER NOT NULL DEFAULT 0, prod_deleted INTEGER NOT NULL DEFAULT 0, test_added INTEGER NOT NULL DEFAULT 0, test_deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (repo, iid))",
    f"CREATE TABLE IF NOT EXISTS issue_mrs (issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE, mr_repo TEXT NOT NULL, mr_iid INTEGER NOT NULL, relation TEXT NOT NULL CHECK (relation IN ({_in(MR_RELATIONS)})), anchor_level TEXT NOT NULL DEFAULT 'L2' CHECK (anchor_level IN ('L1', 'L2', 'L3', 'misc')), evidence TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, PRIMARY KEY (issue_id, mr_repo, mr_iid), FOREIGN KEY (mr_repo, mr_iid) REFERENCES mrs(repo, iid) ON DELETE RESTRICT)",
    f"CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT, seq INTEGER NOT NULL CHECK (seq >= 1), from_bot TEXT NOT NULL, to_bot TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'working' CHECK (status IN ({_in(TICKET_STATUSES)})), wait_kind TEXT CHECK (wait_kind IS NULL OR wait_kind IN ({_in(WAIT_KINDS)})), wait_until TEXT, wait_reason TEXT, expected_scope TEXT NOT NULL DEFAULT 'medium' CHECK (expected_scope IN ({_in(EXPECTED_SCOPES)})), orca_item_id INTEGER, orca_chat_id TEXT, session_scope TEXT, request_id TEXT, handoff_msg_id TEXT, latest_note TEXT NOT NULL DEFAULT '', reopen_count INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT, UNIQUE (issue_id, seq), CHECK ((status = 'waiting' AND wait_kind IS NOT NULL) OR (status != 'waiting' AND wait_kind IS NULL)))",
    f"CREATE TABLE IF NOT EXISTS acceptances (id TEXT PRIMARY KEY, issue_id TEXT REFERENCES issues(id) ON DELETE RESTRICT, milestone_id TEXT REFERENCES milestones(id) ON DELETE RESTRICT, kind TEXT NOT NULL CHECK (kind IN ({_in(ACCEPTANCE_KINDS)})), title TEXT NOT NULL, criteria TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ({_in(ACCEPTANCE_STATUSES)})), required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)), mr_repo TEXT, mr_iid INTEGER, baseline_a TEXT, measured_b TEXT, metrics_json TEXT, evidence_ref TEXT, due_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, verified_at TEXT, CHECK ((issue_id IS NOT NULL) != (milestone_id IS NOT NULL)), CHECK ((mr_repo IS NULL) = (mr_iid IS NULL)), CHECK (kind = 'mr_merge' OR (mr_repo IS NULL AND mr_iid IS NULL)), FOREIGN KEY (mr_repo, mr_iid) REFERENCES mrs(repo, iid) ON DELETE RESTRICT)",
    f"CREATE TABLE IF NOT EXISTS worker_runs (id TEXT PRIMARY KEY, ticket_id TEXT REFERENCES tickets(id) ON DELETE RESTRICT, issue_id TEXT REFERENCES issues(id) ON DELETE RESTRICT, dispatch_id TEXT, bot_name TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ({_in(WORKER_ACTIONS)})), review_level TEXT CHECK (review_level IS NULL OR review_level IN ({_in(REVIEW_LEVELS)})), model TEXT NOT NULL DEFAULT '', effort TEXT, round_no INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1), review_round INTEGER, head_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', resumed_from TEXT, attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1), p0 INTEGER, p1 INTEGER, p2_count INTEGER, blocking INTEGER CHECK (blocking IS NULL OR blocking IN (0, 1)), session_scope TEXT, dedupe_key TEXT, verdict TEXT CHECK (verdict IS NULL OR verdict IN ({_in(RUN_VERDICTS)})), summary TEXT, metrics_json TEXT, started_at TEXT NOT NULL, finished_at TEXT)",
    f"CREATE TABLE IF NOT EXISTS broadcast_cursors (entity_type TEXT NOT NULL CHECK (entity_type IN ({_in(BROADCAST_ENTITY_TYPES)})), entity_key TEXT NOT NULL, slot_key TEXT NOT NULL DEFAULT '', seen_hash TEXT NOT NULL DEFAULT '', owner_ack_sha TEXT, decided_note TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (entity_type, entity_key))",
    "CREATE TABLE IF NOT EXISTS ingest_dedupe (dedupe_key TEXT PRIMARY KEY, source_channel TEXT NOT NULL, entity_key TEXT, recorded_at TEXT NOT NULL)",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_inbox_insert BEFORE INSERT ON milestones WHEN (SELECT kind FROM projects WHERE id = NEW.project_id) = 'inbox' BEGIN SELECT RAISE(ABORT, 'milestone_inbox_forbidden: project kind=inbox cannot own milestones'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_inbox_update BEFORE UPDATE OF project_id ON milestones WHEN (SELECT kind FROM projects WHERE id = NEW.project_id) = 'inbox' BEGIN SELECT RAISE(ABORT, 'milestone_inbox_forbidden: project kind=inbox cannot own milestones'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_projects_kind_inbox BEFORE UPDATE OF kind ON projects WHEN NEW.kind = 'inbox' AND EXISTS (SELECT 1 FROM milestones WHERE project_id = NEW.id) BEGIN SELECT RAISE(ABORT, 'project_inbox_forbidden: project with milestones cannot become inbox'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_issues_milestone_insert BEFORE INSERT ON issues WHEN NEW.milestone_id IS NOT NULL AND COALESCE((SELECT project_id FROM milestones WHERE id = NEW.milestone_id), '') != NEW.project_id BEGIN SELECT RAISE(ABORT, 'issue_milestone_project_mismatch: issue.project_id must match milestone.project_id'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_issues_milestone_update BEFORE UPDATE OF project_id, milestone_id ON issues WHEN NEW.milestone_id IS NOT NULL AND COALESCE((SELECT project_id FROM milestones WHERE id = NEW.milestone_id), '') != NEW.project_id BEGIN SELECT RAISE(ABORT, 'issue_milestone_project_mismatch: issue.project_id must match milestone.project_id'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_milestones_project_issues BEFORE UPDATE OF project_id ON milestones WHEN NEW.project_id != OLD.project_id AND EXISTS (SELECT 1 FROM issues WHERE milestone_id = NEW.id) BEGIN SELECT RAISE(ABORT, 'milestone_project_change_forbidden: milestone has bound issues'); END",
]
for _name, _table, _cols in (
        ('idx_milestones_project', 'milestones', 'project_id'), ('idx_issues_project', 'issues', 'project_id'),
        ('idx_issues_milestone', 'issues', 'milestone_id'), ('idx_issues_rehome', 'issues', 'rehome_status'),
        ('idx_issue_deps_dep', 'issue_deps', 'depends_on_id'),
        ('idx_issue_mrs_mr', 'issue_mrs', 'mr_repo, mr_iid'), ('idx_tickets_issue', 'tickets', 'issue_id'),
        ('idx_tickets_scope', 'tickets', 'session_scope'), ('idx_tickets_request', 'tickets', 'request_id'),
        ('idx_acceptances_issue', 'acceptances', 'issue_id'), ('idx_acceptances_milestone', 'acceptances', 'milestone_id'),
        ('idx_worker_runs_ticket', 'worker_runs', 'ticket_id'), ('idx_worker_runs_issue', 'worker_runs', 'issue_id'),
        ('idx_worker_runs_dispatch', 'worker_runs', 'dispatch_id'), ('idx_worker_runs_dedupe', 'worker_runs', 'dedupe_key'), ('idx_ingest_dedupe_entity', 'ingest_dedupe', 'entity_key')):
    SCHEMA_STATEMENTS.append(f'CREATE INDEX IF NOT EXISTS {_name} ON {_table}({_cols})')
SCHEMA_STATEMENTS.append("CREATE UNIQUE INDEX IF NOT EXISTS idx_worker_runs_dispatch_unique ON worker_runs(dispatch_id) WHERE dispatch_id IS NOT NULL")
SCHEMA_STATEMENTS.append("CREATE UNIQUE INDEX IF NOT EXISTS idx_issue_mrs_misc_unique ON issue_mrs(mr_repo, mr_iid) WHERE anchor_level = 'misc'")
SEED_PROJECTS = [('service-a', 'ServiceA', 'business', 'ServiceA 调优与编排仓库'), ('service-b', 'ServiceB', 'business', 'Org Torch ServiceB 推理优化'), ('pilot', 'Pilot', 'business', 'Erdos Pilot 服务'),
                 ('serving-skills', 'Serving Skills', 'business', 'Serving 通用技能仓'), ('local-env', 'Local Env', 'infra', '本地环境、运维与IM桥接'), ('misc', 'Misc / Inbox', 'inbox', '未归类事项收件箱')]
SEED_MILESTONES = [
    ('M-MT-Refactor', 'service-a', 'ServiceA 重构', '编排层精简与 Unified Core'), ('M-MT-Diurnal', 'service-a', 'ServiceA 复盘与日报', '每日复盘与周期回顾'), ('M-MT-TagRSI', 'service-a', 'ServiceA Tag 与 RSI', '标签迁移与自动改进'), ('M-MT-Sandbox', 'service-a', 'ServiceA Sandbox', '隔离沙箱与端到端检查'),
    ('M-MT-CIReview', 'service-a', 'ServiceA CI 与审查', 'CI 与代码审查机制'), ('M-MT-Snapshot', 'service-a', 'ServiceA Snapshot', '快照迁移与编译调优'), ('M-MT-Collab', 'service-a', 'ServiceA 协作评审', '跨作者协作评审'), ('M-MH-Pipeline', 'service-b', 'ServiceB Pipeline', 'Pipeline 串联与资源合并'),
    ('M-MH-Qianchuan', 'service-b', 'ServiceB 千川', 'Qianchuan 推理优化'), ('M-MH-Processor', 'service-b', 'ServiceB Processor', 'Processor 重构与优化'), ('M-MH-PoolingH2', 'service-b', 'ServiceB Pooling H2', 'Pooling H2D 与延迟搬运'), ('M-MH-Overload', 'service-b', 'ServiceB 过载保护', '准入与过载保护'),
    ('M-MH-Review', 'service-b', 'ServiceB 评审与精简', '评审、精简与 CI 交割'), ('M-PL-Overload', 'pilot', 'Pilot 过载保护', 'Pilot 过载与超时保护'), ('M-SS-Core', 'serving-skills', 'Serving Skills 核心', 'Serving 通用技能治理'), ('M-ENV-Review', 'local-env', '环境评审与门禁', '审查流水线与门禁'),
    ('M-ENV-Ops', 'local-env', '环境运维与巡检', '本地运维、巡检与自动化'), ('M-ENV-Bridge', 'local-env', '环境IM桥接', 'IM桥接与消息投递'), ('M-ENV-Perf', 'local-env', '环境与性能工具', '性能实验与本地工具'),
]

def now_iso(): return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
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

class _WLConn(sqlite3.Connection): pass
def _ensure(conn):
    if getattr(conn, '_wl_schema_ok', False): return
    ver = conn.execute('PRAGMA user_version').fetchone()[0]
    if ver > SCHEMA_VERSION: raise SchemaVersionError(f'unsupported schema user_version={ver} > {SCHEMA_VERSION}; refusing operation')
    if ver != SCHEMA_VERSION: raise WorkLedgerError(f'database not initialized (user_version={ver}); run init first')
    try: conn._wl_schema_ok = True
    except AttributeError: pass
def _open(path, writable):
    conn = sqlite3.connect(path, isolation_level=None, timeout=5, factory=_WLConn)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout=2000'); conn.execute('PRAGMA foreign_keys=ON')
        ver = conn.execute('PRAGMA user_version').fetchone()[0]
        if ver > SCHEMA_VERSION: raise SchemaVersionError(f'unsupported schema user_version={ver} > {SCHEMA_VERSION}; refusing operation')
        if writable:
            if str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() != 'wal': conn.execute('PRAGMA journal_mode=WAL')
            os.chmod(path, 0o600)
        conn._wl_schema_ok = (ver == SCHEMA_VERSION)
        return conn
    except Exception:
        conn.close(); raise
def connect(db_path=None, writable=False):
    path = _abs(db_path or default_db_path())
    if not os.path.exists(path): raise WorkLedgerError(f'database not found: {path}')
    return _open(path, writable)
_SAVEPOINT_SEQ = 0
class tx:
    def __init__(self, conn, check=True): self.conn, self.check = conn, check
    def __enter__(self):
        global _SAVEPOINT_SEQ
        if self.check: _ensure(self.conn)
        if self.conn.in_transaction:
            _SAVEPOINT_SEQ += 1
            self.sp = f'wl_sp_{_SAVEPOINT_SEQ}'
            self.conn.execute(f'SAVEPOINT {self.sp}')
        else:
            self.sp = None
            self.conn.execute('BEGIN IMMEDIATE')
        return self.conn
    def __exit__(self, exc_type, exc, tb):
        if self.sp is None:
            if exc_type is not None:
                if self.conn.in_transaction: self.conn.execute('ROLLBACK')
            else:
                if self.conn.in_transaction: self.conn.execute('COMMIT')
        else:
            if exc_type is not None:
                if self.conn.in_transaction:
                    self.conn.execute(f'ROLLBACK TO {self.sp}'); self.conn.execute(f'RELEASE {self.sp}')
            else:
                if self.conn.in_transaction: self.conn.execute(f'RELEASE {self.sp}')
        return False
def _cols(conn, table):
    return {r[1] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()}
def _add_col(conn, table, col, ddl):
    if col not in _cols(conn, table): conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')
def _upgrade_v1_to_v2(conn):
    '''Idempotent v1->v2 schema upgrade preserving seed/business rows and FKs.'''
    if conn.in_transaction: conn.execute('ROLLBACK')
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        conn.execute('BEGIN IMMEDIATE')
        old_tickets = _cols(conn, 'tickets'); old_runs = _cols(conn, 'worker_runs')
        if 'session_scope' not in old_tickets or 'reopen_count' not in old_tickets or 'request_id' not in old_tickets:
            conn.execute(f"CREATE TABLE tickets_v2 (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT, seq INTEGER NOT NULL CHECK (seq >= 1), from_bot TEXT NOT NULL, to_bot TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'working' CHECK (status IN ({_in(TICKET_STATUSES)})), wait_kind TEXT CHECK (wait_kind IS NULL OR wait_kind IN ({_in(WAIT_KINDS)})), wait_until TEXT, wait_reason TEXT, expected_scope TEXT NOT NULL DEFAULT 'medium' CHECK (expected_scope IN ({_in(EXPECTED_SCOPES)})), orca_item_id INTEGER, orca_chat_id TEXT, session_scope TEXT, request_id TEXT, handoff_msg_id TEXT, latest_note TEXT NOT NULL DEFAULT '', reopen_count INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT, UNIQUE (issue_id, seq), CHECK ((status = 'waiting' AND wait_kind IS NOT NULL) OR (status != 'waiting' AND wait_kind IS NULL)))")
            sel = ['id', 'issue_id', 'seq', 'from_bot', 'to_bot', 'title', 'status', 'wait_kind', 'wait_until', 'wait_reason', 'expected_scope', 'orca_item_id', 'orca_chat_id', 'handoff_msg_id', 'latest_note', 'created_at', 'updated_at', 'closed_at']
            dest = sel + ['session_scope', 'request_id', 'reopen_count']
            vals = sel + ['NULL', 'NULL', '0']
            conn.execute(f"INSERT INTO tickets_v2 ({','.join(dest)}) SELECT {','.join(vals)} FROM tickets")
            conn.execute('DROP TABLE tickets'); conn.execute('ALTER TABLE tickets_v2 RENAME TO tickets')
        if 'issue_id' not in old_runs or 'attempt_no' not in old_runs:
            conn.execute(f"CREATE TABLE worker_runs_v2 (id TEXT PRIMARY KEY, ticket_id TEXT REFERENCES tickets(id) ON DELETE RESTRICT, issue_id TEXT REFERENCES issues(id) ON DELETE RESTRICT, dispatch_id TEXT, bot_name TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ({_in(WORKER_ACTIONS)})), review_level TEXT CHECK (review_level IS NULL OR review_level IN ({_in(REVIEW_LEVELS)})), model TEXT NOT NULL DEFAULT '', effort TEXT, round_no INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1), review_round INTEGER, head_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', resumed_from TEXT, attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1), p0 INTEGER, p1 INTEGER, p2_count INTEGER, blocking INTEGER CHECK (blocking IS NULL OR blocking IN (0, 1)), session_scope TEXT, dedupe_key TEXT, verdict TEXT CHECK (verdict IS NULL OR verdict IN ({_in(RUN_VERDICTS)})), summary TEXT, metrics_json TEXT, started_at TEXT NOT NULL, finished_at TEXT)")
            conn.execute("INSERT INTO worker_runs_v2 (id,ticket_id,issue_id,dispatch_id,bot_name,action,review_level,model,effort,round_no,verdict,summary,metrics_json,started_at,finished_at) SELECT w.id,w.ticket_id,t.issue_id,w.dispatch_id,w.bot_name,w.action,w.review_level,w.model,w.effort,w.round_no,w.verdict,w.summary,w.metrics_json,w.started_at,w.finished_at FROM worker_runs w LEFT JOIN tickets t ON t.id=w.ticket_id")
            conn.execute('DROP TABLE worker_runs'); conn.execute('ALTER TABLE worker_runs_v2 RENAME TO worker_runs')
        _add_col(conn, 'issues', 'rehome_candidate', 'INTEGER NOT NULL DEFAULT 0 CHECK (rehome_candidate IN (0, 1))')
        _add_col(conn, 'issues', 'rehome_status', "TEXT CHECK (rehome_status IS NULL OR rehome_status IN ('pending', 'done'))")
        _add_col(conn, 'issues', 'rehomed_to', 'TEXT')
        _add_col(conn, 'issues', 'rehomed_at', 'TEXT')
        _add_col(conn, 'issues', 'reopen_count', 'INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0)')
        _add_col(conn, 'mrs', 'author_role', f"TEXT NOT NULL DEFAULT 'owner' CHECK (author_role IN ({_in(AUTHOR_ROLES)}))")
        _add_col(conn, 'issue_mrs', 'anchor_level', "TEXT NOT NULL DEFAULT 'L2' CHECK (anchor_level IN ('L1', 'L2', 'L3', 'misc'))")
        _add_col(conn, 'issue_mrs', 'evidence', "TEXT NOT NULL DEFAULT ''")
        for stmt in SCHEMA_STATEMENTS:
            if stmt.startswith('CREATE TABLE IF NOT EXISTS ingest_dedupe') or stmt.startswith('CREATE TRIGGER IF NOT EXISTS') or stmt.startswith('CREATE INDEX IF NOT EXISTS') or stmt.startswith('CREATE UNIQUE INDEX IF NOT EXISTS'):
                conn.execute(stmt)
        bad = conn.execute('PRAGMA foreign_key_check').fetchall()
        if bad: raise WorkLedgerError(f'v1->v2 upgrade foreign_key_check failed: {len(bad)} row(s)')
        conn.execute('PRAGMA user_version=2')
        conn.execute('COMMIT')
    except Exception:
        if conn.in_transaction: conn.execute('ROLLBACK')
        raise
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


def _upgrade_v2_to_v3(conn):
    '''Idempotent v2->v3 upgrade: rebuild acceptances CHECK to include test_deliverable; preserve rows/IDs/FKs/triggers.'''
    if conn.in_transaction: conn.execute('ROLLBACK')
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='acceptances'").fetchone()
        cur_sql = (row[0] if row else '') or ''
        if 'test_deliverable' not in cur_sql:
            ddl = next(st for st in SCHEMA_STATEMENTS if st.startswith('CREATE TABLE IF NOT EXISTS acceptances'))
            new_ddl = ddl.replace('CREATE TABLE IF NOT EXISTS acceptances (', 'CREATE TABLE acceptances_v3 (', 1)
            conn.execute('DROP TABLE IF EXISTS acceptances_v3')
            conn.execute(new_ddl)
            cols = ['id', 'issue_id', 'milestone_id', 'kind', 'title', 'criteria', 'status', 'required', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'created_at', 'updated_at', 'verified_at']
            collist = ','.join(cols)
            conn.execute(f"INSERT INTO acceptances_v3 (rowid,{collist}) SELECT rowid,{collist} FROM acceptances")
            conn.execute('DROP TABLE acceptances')
            conn.execute('ALTER TABLE acceptances_v3 RENAME TO acceptances')
        for stmt in SCHEMA_STATEMENTS:
            if stmt.startswith('CREATE TABLE IF NOT EXISTS ingest_dedupe') or stmt.startswith('CREATE TRIGGER IF NOT EXISTS') or stmt.startswith('CREATE INDEX IF NOT EXISTS') or stmt.startswith('CREATE UNIQUE INDEX IF NOT EXISTS'):
                conn.execute(stmt)
        bad = conn.execute('PRAGMA foreign_key_check').fetchall()
        if bad: raise WorkLedgerError(f'v2->v3 upgrade foreign_key_check failed: {len(bad)} row(s)')
        conn.execute('PRAGMA user_version=3')
        conn.execute('COMMIT')
    except Exception:
        if conn.in_transaction: conn.execute('ROLLBACK')
        raise
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


def _ensure_worker_runs_verdict_check(conn):
    '''Idempotent lossless CHECK upgrade for worker_runs.verdict; preserves rows/columns/indexes/FKs and never changes user_version.'''
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='worker_runs'").fetchone()
    cur_sql = (row[0] if row else '') or ''
    if not cur_sql or "'test_rejected'" in cur_sql or '"test_rejected"' in cur_sql: return False
    if 'verdict' not in cur_sql: return False
    pat = re.compile(r"verdict\s+TEXT\s+CHECK\s*\(\s*verdict\s+IS\s+NULL\s+OR\s+verdict\s+IN\s*\([^)]*\)\s*\)")
    new_check = f"verdict TEXT CHECK (verdict IS NULL OR verdict IN ({_in(RUN_VERDICTS)}))"
    new_sql, count = pat.subn(new_check, cur_sql, count=1)
    if count != 1: raise WorkLedgerError('worker_runs verdict CHECK DDL not recognized for lossless upgrade')
    tmp = 'worker_runs__verdict_upgrade'
    new_ddl = re.sub(r'^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`\[]?worker_runs["`\]]?', f'CREATE TABLE {tmp}', new_sql, count=1, flags=re.I)
    extras = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='worker_runs' AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()]
    cols = [r[1] for r in conn.execute('PRAGMA table_info(worker_runs)').fetchall()]
    def _rebuild():
        conn.execute(f'DROP TABLE IF EXISTS {tmp}')
        conn.execute(new_ddl)
        collist = ','.join('"' + str(c).replace('"', '""') + '"' for c in cols)
        conn.execute(f'INSERT INTO {tmp} (rowid,{collist}) SELECT rowid,{collist} FROM worker_runs')
        conn.execute('DROP TABLE worker_runs')
        conn.execute(f'ALTER TABLE {tmp} RENAME TO worker_runs')
        for sql in extras:
            try: conn.execute(sql)
            except sqlite3.OperationalError: pass
        bad = conn.execute('PRAGMA foreign_key_check').fetchall()
        if bad: raise WorkLedgerError(f'worker_runs verdict CHECK upgrade foreign_key_check failed: {len(bad)} row(s)')
    if conn.in_transaction: _rebuild()
    else:
        with tx(conn, check=False): _rebuild()
    return True


def init_db(db_path=None):
    path = _abs(db_path or default_db_path()); parent = os.path.dirname(path)
    if parent: os.makedirs(parent, exist_ok=True)
    conn = _open(path, True)
    try:
        ver = conn.execute('PRAGMA user_version').fetchone()[0]
        if ver > SCHEMA_VERSION: raise SchemaVersionError(f'unsupported schema user_version={ver} > {SCHEMA_VERSION}; refusing operation')
        if ver == 1:
            _upgrade_v1_to_v2(conn); ver = 2
        if ver == 2:
            _upgrade_v2_to_v3(conn); ver = 3
        if ver == 0:
            with tx(conn, check=False):
                for stmt in SCHEMA_STATEMENTS: conn.execute(stmt)
                conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        else:
            with tx(conn, check=False):
                for stmt in SCHEMA_STATEMENTS:
                    if stmt.startswith('CREATE TABLE IF NOT EXISTS ingest_dedupe') or stmt.startswith('CREATE TRIGGER IF NOT EXISTS') or stmt.startswith('CREATE INDEX IF NOT EXISTS') or stmt.startswith('CREATE UNIQUE INDEX IF NOT EXISTS'):
                        conn.execute(stmt)
        _ensure_worker_runs_verdict_check(conn)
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
ISSUE_UPD = ('project_id', 'milestone_id', 'title', 'summary', 'status', 'remote_issue_ref', 'owner_card_item_id', 'rehome_candidate', 'rehome_status', 'rehomed_to', 'rehomed_at')
TERMINAL_ISSUE_STATUSES = _fs('done', 'canceled')
TERMINAL_TICKET_STATUSES = _fs('closed')
ACTIVE_TRANSITION_TARGETS = _fs('working', 'planned', 'open', 'active')
_UNSET = object()
def _illegal_transition(from_status, to_status):
    return WorkLedgerError(f'illegal_state_transition:{from_status}->{to_status}', from_status=from_status, to_status=to_status)
def _issue_guard(issue, target, *, reopen=False, reason=None):
    if issue is None: return
    old = issue['status']
    if old == target: return
    if old == 'canceled': raise _illegal_transition(old, target)
    if old == 'done':
        clean = str(reason or '').strip()
        if not (reopen and clean and target == 'active'): raise _illegal_transition(old, target)
def _guard_outcome(issue, target='working', level='L2'):
    try: _issue_guard(issue, target)
    except WorkLedgerError as exc: return _outcome(False, str(exc), level, f'issue:{issue["id"]}', None, [])
    return None
def _transition_ticket(conn, ticket, target, *, reopen=False, reason=None, audit_log=None, now=None, wait_kind=_UNSET, wait_until=_UNSET, wait_reason=_UNSET, latest_note=_UNSET, extra=None, wait_default=None):
    _enum('ticket status', target, TICKET_STATUSES)
    now = now or now_iso()
    issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (ticket['issue_id'],)) if ticket.get('issue_id') else None
    old = ticket['status']; clean = str(reason or '').strip()
    if old in TERMINAL_TICKET_STATUSES and target != old:
        if not (reopen and clean and target == 'working'): raise _illegal_transition(old, target)
    if target != 'closed': _issue_guard(issue, target)
    changes = dict(extra or {}); changes['status'] = target
    if target == 'closed':
        changes.update(wait_kind=None, wait_until=None, wait_reason=None, closed_at=ticket.get('closed_at') or now)
    elif target == 'waiting':
        raw = (ticket.get('wait_kind') if old == 'waiting' else wait_default) if wait_kind is _UNSET else wait_kind
        wk = _ticket_wait('waiting', raw)
        wu = (ticket.get('wait_until') if old == 'waiting' else None) if wait_until is _UNSET else wait_until
        wr = (ticket.get('wait_reason') if old == 'waiting' else None) if wait_reason is _UNSET else wait_reason
        changes.update(wait_kind=wk, wait_until=wu, wait_reason=wr, closed_at=None)
    else:
        if wait_kind is not _UNSET and wait_kind is not None: raise WorkLedgerError('wait_kind is only allowed when ticket status=waiting')
        changes.update(wait_kind=None, wait_until=None, wait_reason=None, closed_at=None)
    if latest_note is not _UNSET: changes['latest_note'] = latest_note
    if old in TERMINAL_TICKET_STATUSES and target != old:
        changes['reopen_count'] = int(ticket.get('reopen_count') or 0) + 1
        _audit_record(audit_log, {'ts': now, 'action': 'ticket_reopen', 'entity_type': 'ticket', 'ticket_id': ticket['id'], 'from_status': old, 'to_status': target, 'reason': clean})
    _update(conn, 'tickets', {'id': ticket['id']}, dict(changes, updated_at=now))
    return _one(conn, 'SELECT * FROM tickets WHERE id=?', (ticket['id'],))
def resolve_audit_log(path=None):
    explicit = path if path is not None else os.environ.get('WORK_LEDGER_AUDIT_LOG')
    if explicit and str(explicit).strip(): return _abs(explicit)
    return os.path.join(orca_root(), 'state', 'work_ledger_audit.jsonl')
def _audit_enabled(path=None):
    if path and str(path).strip(): return True
    return bool((os.environ.get('WORK_LEDGER_AUDIT_LOG') or '').strip())
def _audit_record(path, record):
    _append_audit(resolve_audit_log(path), record)
def issue_create(conn, project_id, title, milestone_id=None, summary='', status='open', remote_issue_ref=None, owner_card_item_id=None, issue_id=None, rehome_candidate=0, rehome_status=None):
    _enum('issue status', status, ISSUE_STATUSES)
    if status not in ('open', 'active'): raise WorkLedgerError('issue create status must be open or active; use issue close for done/canceled')
    rehome_candidate = _bool01('rehome_candidate', rehome_candidate)
    if rehome_status is not None: _enum('rehome_status', rehome_status, _fs('pending', 'done'))
    now = now_iso()
    with tx(conn):
        iid = issue_id or _next_id(conn, 'issues', 'ISS-')
        _insert(conn, 'issues', {'id': iid, 'project_id': project_id, 'milestone_id': milestone_id, 'title': title, 'summary': summary, 'status': status, 'remote_issue_ref': remote_issue_ref, 'owner_card_item_id': owner_card_item_id, 'rehome_candidate': rehome_candidate, 'rehome_status': rehome_status, 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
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
def issue_update(conn, issue_id, reopen=False, reason=None, audit_log=None, **fields):
    _check_fields('issue', fields, ISSUE_UPD)
    if 'status' in fields:
        if fields['status'] in ('done', 'canceled'):
            raise WorkLedgerError('issue status done/canceled is gated; use issue close with acceptance checks')
        _enum('issue status', fields['status'], ISSUE_STATUSES)
    if 'rehome_candidate' in fields: fields['rehome_candidate'] = _bool01('rehome_candidate', fields['rehome_candidate'])
    if 'rehome_status' in fields and fields['rehome_status'] is not None: _enum('rehome_status', fields['rehome_status'], _fs('pending', 'done'))
    now = now_iso(); changes = dict(fields); audit = None
    with tx(conn):
        cur = _get(conn, 'issues', issue_id)
        if 'status' in changes:
            old, new = cur['status'], changes['status']
            if old in TERMINAL_ISSUE_STATUSES and new != old:
                clean = str(reason or '').strip()
                _issue_guard(cur, new, reopen=reopen, reason=reason)
                changes['reopen_count'] = int(cur.get('reopen_count') or 0) + 1
                audit = {'ts': now, 'action': 'issue_reopen', 'entity_type': 'issue', 'issue_id': issue_id, 'from_status': old, 'to_status': new, 'reason': clean}
            if new in ('open', 'active'): changes['closed_at'] = None
        _update(conn, 'issues', {'id': issue_id}, dict(changes, updated_at=now))
        if audit is not None: _audit_record(audit_log, audit)
    return _get(conn, 'issues', issue_id)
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
            conn.execute('UPDATE acceptances SET updated_at=? WHERE issue_id=?', (now, issue_id))
        else:
            unpassed = _all(conn, "SELECT id,kind,title,status,required FROM acceptances WHERE issue_id=? AND required=1 AND status NOT IN ('passed','waived') ORDER BY id", (issue_id,))
            tgate = check_test_deliverable_gate(conn, issue_id=issue_id, head_sha=None, allow_waived=True)
            if not tgate['ok']:
                ids = {r['id'] for r in tgate.get('acceptances', []) if not r.get('ok')}
                extra = _all(conn, 'SELECT id,kind,title,status,required FROM acceptances WHERE issue_id=? AND kind='"'"'test_deliverable'"'"' AND required=1 ORDER BY id', (issue_id,))
                known = {r['id'] for r in unpassed}
                for row in extra:
                    if row['id'] in ids and row['id'] not in known:
                        row = dict(row); row['reasons'] = tgate.get('reasons', []); unpassed.append(row); known.add(row['id'])
            clean_reason = str(reason or '').strip()
            if unpassed and (not force_waive or not clean_reason): raise AcceptanceGateError(issue_id, unpassed)
            evidence = audit = None
            if unpassed:
                evidence = 'force-waive: ' + clean_reason
                audit = {'ts': now, 'action': 'issue_close_force_waive', 'issue_id': issue_id, 'from_status': issue['status'], 'to_status': 'done', 'reason': clean_reason, 'waived_acceptance_ids': [a['id'] for a in unpassed], 'evidence_ref': evidence}
            for acc in unpassed: _update(conn, 'acceptances', {'id': acc['id']}, {'status': 'waived', 'evidence_ref': evidence, 'verified_at': now, 'updated_at': now})
            if not unpassed: conn.execute('UPDATE acceptances SET updated_at=? WHERE issue_id=?', (now, issue_id))
            _update(conn, 'issues', {'id': issue_id}, {'status': 'done', 'closed_at': now, 'updated_at': now})
            if audit is not None: _audit_record(audit_log, audit)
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
def _normalize_wait_kind(raw):
    if raw is None: return None
    norm = protocols.normalize_wait_kind(raw)
    if norm is None: raise WorkLedgerError(f'invalid wait_kind: {raw!r}; allowed={sorted(WAIT_KINDS)}')
    return norm
def _ticket_wait(status, wait_kind):
    _enum('ticket status', status, TICKET_STATUSES)
    if status == 'waiting':
        if wait_kind is None: raise WorkLedgerError('ticket status=waiting requires wait_kind')
        return _normalize_wait_kind(wait_kind)
    if wait_kind is not None: raise WorkLedgerError('wait_kind is only allowed when ticket status=waiting')
    return None
def ticket_create(conn, issue_id, from_bot, to_bot, title, status='working', wait_kind=None, wait_until=None, wait_reason=None, expected_scope='medium', orca_item_id=None, orca_chat_id=None, session_scope=None, request_id=None, handoff_msg_id=None, latest_note='', ticket_id=None):
    wait_kind = _ticket_wait(status, wait_kind); _enum('expected_scope', expected_scope, EXPECTED_SCOPES)
    if status != 'waiting': wait_until = wait_reason = None
    now = now_iso()
    with tx(conn):
        issue = _get(conn, 'issues', issue_id); _issue_guard(issue, status)
        tid = ticket_id or _next_id(conn, 'tickets', 'TKT-')
        seq = conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM tickets WHERE issue_id=?', (issue_id,)).fetchone()[0]
        _insert(conn, 'tickets', {'id': tid, 'issue_id': issue_id, 'seq': seq, 'from_bot': from_bot, 'to_bot': to_bot, 'title': title, 'status': status, 'wait_kind': wait_kind, 'wait_until': wait_until, 'wait_reason': wait_reason, 'expected_scope': expected_scope, 'orca_item_id': orca_item_id, 'orca_chat_id': orca_chat_id, 'session_scope': session_scope, 'request_id': request_id, 'handoff_msg_id': handoff_msg_id, 'latest_note': latest_note, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': now if status == 'closed' else None})
    return _get(conn, 'tickets', tid)
TICKET_UPD = ('from_bot', 'to_bot', 'title', 'status', 'wait_kind', 'wait_until', 'wait_reason', 'expected_scope', 'orca_item_id', 'orca_chat_id', 'session_scope', 'request_id', 'handoff_msg_id', 'latest_note')
def ticket_update(conn, ticket_id, reopen=False, reason=None, audit_log=None, **fields):
    _check_fields('ticket', fields, TICKET_UPD)
    if 'status' in fields: _enum('ticket status', fields['status'], TICKET_STATUSES)
    if 'expected_scope' in fields: _enum('expected_scope', fields['expected_scope'], EXPECTED_SCOPES)
    with tx(conn):
        cur = _get(conn, 'tickets', ticket_id); now = now_iso()
        target = fields.get('status', cur['status'])
        extra = {k: v for k, v in fields.items() if k not in ('status', 'wait_kind', 'wait_until', 'wait_reason', 'latest_note')}
        kwargs = {'reopen': reopen, 'reason': reason, 'audit_log': audit_log, 'now': now, 'extra': extra}
        if 'wait_kind' in fields: kwargs['wait_kind'] = fields['wait_kind']
        elif target == 'waiting': kwargs['wait_kind'] = cur['wait_kind']
        if 'wait_until' in fields: kwargs['wait_until'] = fields['wait_until']
        if 'wait_reason' in fields: kwargs['wait_reason'] = fields['wait_reason']
        if 'latest_note' in fields: kwargs['latest_note'] = fields['latest_note']
        _transition_ticket(conn, cur, target, **kwargs)
    return _get(conn, 'tickets', ticket_id)
def ticket_close(conn, ticket_id, latest_note=None):
    with tx(conn):
        cur = _get(conn, 'tickets', ticket_id)
        _transition_ticket(conn, cur, 'closed', latest_note=(latest_note if latest_note is not None else _UNSET))
    return _get(conn, 'tickets', ticket_id)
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
MR_FIELDS = ('head_sha', 'state', 'draft', 'author', 'author_role', 'title', 'merge_status', 'approval', 'ci_summary', 'unresolved_threads', 'updated_at', 'last_synced_at', 'source_branch', 'target_branch', 'reviewers', 'merged_at', 'files_changed', 'prod_added', 'prod_deleted', 'test_added', 'test_deleted')
MR_INT_FIELDS = ('unresolved_threads', 'files_changed', 'prod_added', 'prod_deleted', 'test_added', 'test_deleted')
def mr_upsert(conn, repo, iid, **fields):
    if not isinstance(repo, str) or not repo.strip(): raise WorkLedgerError('mr repo is required')
    iid = _int_pos('mr iid', iid); _check_fields('mr', fields, MR_FIELDS); changes = dict(fields)
    if 'state' in changes: _enum('mr state', changes['state'], MR_STATES)
    if 'draft' in changes: changes['draft'] = _bool01('mr draft', changes['draft'])
    if 'author_role' in changes: _enum('author_role', changes['author_role'], AUTHOR_ROLES)
    for key in MR_INT_FIELDS:
        if key in changes: changes[key] = _int_pos(key, changes[key], 0)
    with tx(conn):
        exists = conn.execute('SELECT 1 FROM mrs WHERE repo=? AND iid=?', (repo, iid)).fetchone()
        if exists is None:
            row = {k: (None if k == 'merged_at' else '') for k in MR_FIELDS}
            row.update(state='open', draft=0, author_role='owner', unresolved_threads=0, files_changed=0, prod_added=0, prod_deleted=0, test_added=0, test_deleted=0)
            row.update(changes, repo=repo, iid=iid); _insert(conn, 'mrs', row)
        elif changes: _update(conn, 'mrs', {'repo': repo, 'iid': iid}, changes)
    return _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
def mr_list(conn, repo=None, iid=None, state=None):
    if state is not None: _enum('mr state', state, MR_STATES)
    return _select(conn, 'mrs', [('repo', repo), ('iid', iid), ('state', state)], 'repo, iid')
def mr_link(conn, issue_id, mr_repo, mr_iid, relation='deliverable', anchor_level='L2', evidence=''):
    _enum('mr relation', relation, MR_RELATIONS); _enum('anchor_level', anchor_level, _fs('L1', 'L2', 'L3', 'misc')); mr_iid = _int_pos('mr iid', mr_iid)
    with tx(conn):
        _get(conn, 'issues', issue_id)
        if conn.execute('SELECT 1 FROM mrs WHERE repo=? AND iid=?', (mr_repo, mr_iid)).fetchone() is None: raise WorkLedgerError(f'mr not found: {mr_repo}#{mr_iid}; run mr upsert first')
        conn.execute('INSERT INTO issue_mrs(issue_id,mr_repo,mr_iid,relation,anchor_level,evidence,created_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(issue_id,mr_repo,mr_iid) DO UPDATE SET relation=excluded.relation, anchor_level=excluded.anchor_level, evidence=excluded.evidence', (issue_id, mr_repo, mr_iid, relation, anchor_level, evidence, now_iso()))
    return _one(conn, 'SELECT * FROM issue_mrs WHERE issue_id=? AND mr_repo=? AND mr_iid=?', (issue_id, mr_repo, mr_iid))
def run_start(conn, ticket_id, bot_name, action, model, dispatch_id=None, review_level=None, effort=None, round_no=1, verdict='running', summary=None, metrics_json=None, run_id=None, started_at=None, issue_id=None, review_round=None, head_sha='', stage='', resumed_from=None, attempt_no=1, p0=None, p1=None, p2_count=None, blocking=None, session_scope=None, dedupe_key=None):
    _enum('worker action', action, WORKER_ACTIONS); _enum('review_level', review_level, REVIEW_LEVELS, nullable=True); _enum('run verdict', verdict, RUN_VERDICTS, nullable=True); round_no = _int_pos('round_no', round_no); attempt_no = _int_pos('attempt_no', attempt_no); now = now_iso()
    if blocking is not None: blocking = _bool01('blocking', blocking)
    with tx(conn):
        trow = _get(conn, 'tickets', ticket_id) if ticket_id is not None else None
        if issue_id is not None: _get(conn, 'issues', issue_id)
        elif trow is not None and trow.get('issue_id') is not None: issue_id = trow['issue_id']
        rid = run_id or _next_id(conn, 'worker_runs', 'RUN-')
        _insert(conn, 'worker_runs', {'id': rid, 'ticket_id': ticket_id, 'issue_id': issue_id, 'dispatch_id': dispatch_id, 'bot_name': bot_name, 'action': action, 'review_level': review_level, 'model': model or '', 'effort': effort, 'round_no': round_no, 'review_round': review_round if review_round is not None else (round_no if review_level is not None else None), 'head_sha': head_sha or '', 'stage': stage or '', 'resumed_from': resumed_from, 'attempt_no': attempt_no, 'p0': p0, 'p1': p1, 'p2_count': p2_count, 'blocking': blocking, 'session_scope': session_scope, 'dedupe_key': dedupe_key, 'verdict': verdict, 'summary': summary, 'metrics_json': metrics_json, 'started_at': started_at or now, 'finished_at': None})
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

# ---------- Stage 2 write kernel: anchors, state machine, dedupe, rehome, channels ----------
MISC_REHOME_PENDING = 'pending'
MISC_REHOME_DONE = 'done'
def _outcome(recorded, reason=None, anchor_level='none', entity_key=None, status=None, target_tables=(), **details):
    out = {'recorded': bool(recorded), 'reason': reason, 'anchor_level': anchor_level, 'entity_key': entity_key, 'status': status, 'target_tables': sorted(set(target_tables))}
    if details: out['details'] = details
    return out
def _dedupe_get(conn, key):
    if not key: return None
    return _one(conn, 'SELECT * FROM ingest_dedupe WHERE dedupe_key=?', (key,))
def _dedupe_put(conn, key, source_channel, entity_key, ts=None):
    if not key: return
    conn.execute('INSERT OR IGNORE INTO ingest_dedupe(dedupe_key,source_channel,entity_key,recorded_at) VALUES(?,?,?,?)', (key, source_channel, entity_key, ts or now_iso()))
def inbox_project_id(conn):
    rows = _all(conn, "SELECT id FROM projects WHERE kind='inbox' ORDER BY CASE id WHEN 'misc' THEN 0 WHEN 'proj-inbox' THEN 1 ELSE 2 END, id")
    if rows: return rows[0]['id']
    now = now_iso()
    conn.execute('INSERT INTO projects(id,name,kind,description,created_at,updated_at) VALUES(?,?,?,?,?,?)', ('misc', 'Misc / Inbox', 'inbox', '未归类事项收件箱', now, now))
    return 'misc'
def _project_candidates(conn, hints):
    for hint in hints:
        if not hint: continue
        row = _one(conn, 'SELECT id FROM projects WHERE id=?', (hint,))
        if row: return row['id']
    return None
def default_project_for_repo(conn, repo, workstream=None):
    short = (repo or '').rsplit('/', 1)[-1]
    ws = (workstream or '').strip().lower()
    hints = []
    mapping = {
        'service-a': ['service-a', 'proj-service-a', 'proj-mt'],
        'torch': ['service-b', 'proj-torch', 'proj-fw', 'torch'],
        'erdos': ['pilot', 'proj-erdos', 'erdos'],
        'pilot': ['pilot', 'proj-pilot', 'erdos'],
        'common_skills': ['serving-skills', 'proj-skills', 'common_skills'],
        'serving-skills': ['serving-skills', 'proj-skills', 'common_skills'],
    }
    ws_map = {'mt': ['service-a', 'proj-mt', 'proj-service-a'], 'service-a': ['service-a', 'proj-mt', 'proj-service-a'],
              'torch': ['service-b', 'proj-fw', 'proj-torch', 'torch'], 'fw': ['proj-fw', 'service-b', 'torch'],
              'infra': ['local-env', 'proj-infra'], 'ops': ['local-env', 'proj-infra'], 'local-env': ['local-env', 'proj-infra'],
              'pilot': ['pilot', 'proj-pilot'], 'erdos': ['pilot', 'proj-erdos'], 'serving': ['serving-skills', 'proj-skills']}
    hints.extend(ws_map.get(ws, []))
    hints.extend(mapping.get(short, [short, 'proj-' + short] if short else []))
    found = _project_candidates(conn, hints)
    if found: return found
    # deterministic name match against short repo / workstream (no free-text guessing)
    for name in (short, ws):
        if not name: continue
        row = _one(conn, 'SELECT id FROM projects WHERE lower(name)=? OR lower(id)=?', (name.lower(), name.lower()))
        if row: return row['id']
    return inbox_project_id(conn)
def _resolve_issue_by_item(conn, item_id):
    if item_id is None: return None
    try: n = int(item_id)
    except (TypeError, ValueError): return None
    row = _one(conn, "SELECT * FROM issues WHERE owner_card_item_id=? ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, id LIMIT 1", (n,))
    if row: return row
    row = _one(conn, 'SELECT * FROM issues WHERE id=?', (str(n),))
    if row: return row
    t = _one(conn, 'SELECT * FROM tickets WHERE orca_item_id=? AND issue_id IS NOT NULL ORDER BY id LIMIT 1', (n,))
    return _one(conn, 'SELECT * FROM issues WHERE id=?', (t['issue_id'],)) if t is not None else None
def _ticket_for_issue(conn, issue_id):
    return _one(conn, "SELECT * FROM tickets WHERE issue_id=? ORDER BY CASE status WHEN 'closed' THEN 1 ELSE 0 END, seq DESC, id DESC LIMIT 1", (issue_id,))
def _issue_for_ticket(conn, ticket):
    if ticket is None: return None
    return _one(conn, 'SELECT * FROM issues WHERE id=?', (ticket['issue_id'],))
def _active_issue(issue):
    return issue is not None and issue.get('status') in ('open', 'active')
def _parse_anchor_text(text):
    return protocols.parse_headers(text or '')
def _l1_anchor(conn, text='', explicit_issue_ids=None, explicit_ticket_ids=None, explicit_project_ids=None, explicit_milestone_ids=None):
    h = _parse_anchor_text(text); a = h.get('anchors') or {}
    issue_ids = list(dict.fromkeys([str(x) for x in (a.get('issue_ids') or [])] + [str(int(str(x).strip())) if str(x).strip().isdigit() else str(x).strip() for x in (explicit_issue_ids or [])]))
    ticket_ids = list(dict.fromkeys([str(x) for x in (a.get('ticket_ids') or [])] + [str(x) for x in (explicit_ticket_ids or [])]))
    project_ids = list(dict.fromkeys([str(x) for x in (a.get('project_ids') or [])] + [str(x) for x in (explicit_project_ids or [])]))
    milestone_ids = list(dict.fromkeys([str(x) for x in (a.get('milestone_ids') or [])] + [str(x) for x in (explicit_milestone_ids or [])]))
    if len(issue_ids) > 1 or len(ticket_ids) > 1 or len(project_ids) > 1 or len(milestone_ids) > 1:
        first = f'issue:{issue_ids[0]}' if issue_ids else (f'ticket:{ticket_ids[0]}' if ticket_ids else None)
        return {'level': 'L1', 'conflict': 'anchor_conflict:L1_multiple_targets', 'entity_key': first, 'headers': h, 'diagnostics': []}
    issue = ticket = project = milestone = None; diags = []
    if issue_ids:
        issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (str(issue_ids[0]),))
        if issue is None: diags.append({'kind': 'issue', 'id': str(issue_ids[0]), 'entity_key': f'issue:{issue_ids[0]}', 'reason': 'anchor_conflict:L1_issue_not_found'})
    if ticket_ids:
        ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_ids[0]),))
        if ticket is None: diags.append({'kind': 'ticket', 'id': str(ticket_ids[0]), 'entity_key': f'ticket:{ticket_ids[0]}', 'reason': 'anchor_conflict:L1_ticket_not_found'})
        else:
            if issue is not None and ticket['issue_id'] != issue['id']:
                return {'level': 'L1', 'conflict': 'anchor_conflict:L1_multiple_targets', 'entity_key': f'issue:{issue["id"]}', 'headers': h, 'diagnostics': diags}
            if issue is None: issue = _issue_for_ticket(conn, ticket)
    if project_ids:
        project = _one(conn, 'SELECT * FROM projects WHERE id=?', (project_ids[0],))
        if project is None: diags.append({'kind': 'project', 'id': str(project_ids[0]), 'entity_key': f'project:{project_ids[0]}', 'reason': 'anchor_conflict:L1_project_not_found'})
    if milestone_ids:
        milestone = _one(conn, 'SELECT * FROM milestones WHERE id=?', (milestone_ids[0],))
        if milestone is None: diags.append({'kind': 'milestone', 'id': str(milestone_ids[0]), 'entity_key': f'milestone:{milestone_ids[0]}', 'reason': 'anchor_conflict:L1_milestone_not_found'})
        else:
            if project is not None and milestone['project_id'] != project['id']:
                return {'level': 'L1', 'conflict': 'anchor_conflict:L1_multiple_targets', 'entity_key': f'milestone:{milestone["id"]}', 'headers': h, 'diagnostics': diags}
            if project is None: project = _one(conn, 'SELECT * FROM projects WHERE id=?', (milestone['project_id'],))
            if issue is not None and issue.get('milestone_id') and issue['milestone_id'] != milestone['id']:
                return {'level': 'L1', 'conflict': 'anchor_conflict:L1_multiple_targets', 'entity_key': f'issue:{issue["id"]}', 'headers': h, 'diagnostics': diags}
    if issue is not None and project is not None and issue.get('project_id') != project['id']:
        return {'level': 'L1', 'conflict': 'anchor_conflict:L1_multiple_targets', 'entity_key': f'issue:{issue["id"]}', 'headers': h, 'diagnostics': diags}
    return {'level': 'L1', 'conflict': None, 'issue': issue, 'ticket': ticket, 'project': project, 'milestone': milestone, 'issue_ids': issue_ids, 'ticket_ids': ticket_ids, 'project_ids': project_ids, 'milestone_ids': milestone_ids, 'headers': h, 'diagnostics': diags}
def _l1_strict_rejection(l1):
    if l1.get('conflict'): return l1['conflict'], l1.get('entity_key')
    ds = l1.get('diagnostics') or []
    if ds: return ds[0]['reason'], ds[0].get('entity_key')
    return None, None
def _l3_issue_candidates(conn, repo, source_branch='', head_sha=''):
    ids = []
    branch = source_branch or ''
    for m in re.finditer(r'(?:^|[/_.-])(?:item|issue)[-_]?(\d+)(?:$|[/_.-])', branch, re.IGNORECASE):
        issue = _resolve_issue_by_item(conn, int(m.group(1)))
        if _active_issue(issue): ids.append(issue['id'])
    if head_sha or branch:
        cond = []; params = [repo]
        if head_sha: cond.append('head_sha=?'); params.append(head_sha)
        if branch: cond.append('source_branch=?'); params.append(branch)
        rows = _all(conn, f"SELECT DISTINCT im.issue_id FROM mrs m JOIN issue_mrs im ON im.mr_repo=m.repo AND im.mr_iid=m.iid JOIN issues i ON i.id=im.issue_id WHERE m.repo=? AND ({' OR '.join(cond)}) AND i.status IN ('open','active')", params)
        ids.extend(r['issue_id'] for r in rows)
    uniq = []
    for iid in ids:
        if iid not in uniq: uniq.append(iid)
    return uniq
def _misc_issue(conn, key, title=''):
    now = now_iso(); inbox = inbox_project_id(conn)
    issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (key,))
    if issue is None:
        _insert(conn, 'issues', {'id': key, 'project_id': inbox, 'milestone_id': None, 'title': title or f'[misc] {key}', 'summary': '', 'status': 'open', 'remote_issue_ref': None, 'owner_card_item_id': None, 'rehome_candidate': 1, 'rehome_status': MISC_REHOME_PENDING, 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
        issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (key,))
    return issue
def _resolve_anchor(conn, *, text='', item_id=None, ticket_id=None, issue_id=None, dispatch_id=None, chat_id=None, allow_misc=True, misc_key=None):
    l1 = _l1_anchor(conn, text, explicit_issue_ids=([issue_id] if issue_id is not None else None), explicit_ticket_ids=([ticket_id] if ticket_id is not None else None))
    diags = l1.get('diagnostics') or []
    if l1.get('conflict'):
        return {'level': 'L1', 'conflict': l1['conflict'], 'entity_key': l1.get('entity_key'), 'headers': l1.get('headers', {}), 'diagnostics': diags}
    if l1.get('issue') or l1.get('ticket') or l1.get('project') or l1.get('milestone'):
        issue = l1.get('issue'); ticket = l1.get('ticket')
        if ticket is None and issue is not None: ticket = _ticket_for_issue(conn, issue['id'])
        return {'level': 'L1', 'issue': issue, 'ticket': ticket, 'project': l1.get('project'), 'milestone': l1.get('milestone'), 'headers': l1.get('headers', {}), 'diagnostics': diags, 'entity_key': f'issue:{issue["id"]}' if issue else None}
    # L2 exact FKs
    issue = None; ticket = None; evidence = ''
    if item_id is not None:
        issue = _resolve_issue_by_item(conn, item_id); evidence = f'item_id:{item_id}'
    if issue is None and dispatch_id:
        run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,))
        if run is not None:
            issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (run['issue_id'],)) if run.get('issue_id') else None
            if run.get('ticket_id'): ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (run['ticket_id'],))
            if issue is None and ticket is not None: issue = _issue_for_ticket(conn, ticket)
            evidence = f'dispatch_id:{dispatch_id}'
    if issue is None and chat_id:
        ticket = _one(conn, 'SELECT * FROM tickets WHERE orca_chat_id=? ORDER BY updated_at DESC, id DESC LIMIT 1', (chat_id,))
        if ticket is not None: issue = _issue_for_ticket(conn, ticket); evidence = f'orca_chat_id:{chat_id}'
    if issue is not None:
        if ticket is None: ticket = _ticket_for_issue(conn, issue['id'])
        return {'level': 'L2', 'issue': issue, 'ticket': ticket, 'evidence': evidence, 'headers': l1.get('headers', {}), 'diagnostics': diags, 'entity_key': f'issue:{issue["id"]}'}
    if allow_misc:
        key = misc_key
        issue = _misc_issue(conn, key, title=f'[misc] {key}')
        return {'level': 'misc', 'issue': issue, 'ticket': None, 'misc': True, 'evidence': 'no_anchor', 'headers': l1.get('headers', {}), 'diagnostics': diags, 'entity_key': issue['id']}
    return {'level': 'none', 'issue': None, 'ticket': None, 'conflict': None, 'entity_key': None, 'headers': l1.get('headers', {}), 'diagnostics': diags}
def _link_mr_issue(conn, issue_id, repo, iid, relation='deliverable', anchor_level='L2', evidence=''):
    now = now_iso()
    conn.execute('INSERT INTO issue_mrs(issue_id,mr_repo,mr_iid,relation,anchor_level,evidence,created_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(issue_id,mr_repo,mr_iid) DO UPDATE SET relation=excluded.relation, anchor_level=excluded.anchor_level, evidence=excluded.evidence', (issue_id, repo, int(iid), relation, anchor_level, evidence, now))
def _mr_issue_ids(conn, repo, iid):
    return [r['issue_id'] for r in _all(conn, 'SELECT issue_id FROM issue_mrs WHERE mr_repo=? AND mr_iid=? ORDER BY issue_id', (repo, int(iid)))]
def _issue_is_misc(conn, issue_id):
    row = _one(conn, 'SELECT i.id, i.rehome_candidate, i.rehome_status, p.kind FROM issues i LEFT JOIN projects p ON p.id=i.project_id WHERE i.id=?', (str(issue_id),))
    if row is None: return False
    return row.get('kind') == 'inbox' or bool(row.get('rehome_candidate')) or row.get('rehome_status') is not None
def _rehome_misc_links(conn, misc_ids, to_issue_id, anchor_level, evidence, targets):
    touched = set(); remaining = []
    for mid in list(misc_ids):
        if str(mid) == str(to_issue_id): continue
        res = rehome_misc(conn, mid, to_issue_id, anchor_level=anchor_level, evidence=evidence)
        if res.get('recorded'):
            touched.update(res.get('target_tables') or [])
        elif res.get('reason') != 'duplicate_rehome_idempotent':
            remaining.append(mid)
    for t in touched:
        if t not in targets: targets.append(t)
    return remaining
def _mr_refs_in_text(conn, text):
    refs = []
    def add(repo, iid):
        pair = (str(repo), int(iid))
        if pair not in refs: refs.append(pair)
    for m in re.finditer(r'(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)([#!])(\d+)(?!\d)', text or ''):
        add(m.group(1), m.group(3))
    for m in re.finditer(r'/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:-/)?(?:merge_requests|pull)/(\d+)(?!\d)', text or ''):
        add(m.group(1), m.group(2))
    iids = []
    for m in re.finditer(r'(?i)\bMR\s*!?#?\s*(\d+)\b|(?<![A-Za-z0-9_./-])!(\d+)(?!\d)', text or ''):
        iid = int(m.group(1) or m.group(2))
        if iid not in iids: iids.append(iid)
    for iid in iids:
        repos = [r['repo'] for r in _all(conn, 'SELECT DISTINCT repo FROM mrs WHERE iid=? ORDER BY repo', (iid,))]
        if len(repos) == 1: add(repos[0], iid)
    return refs
def _find_mr_merge_acceptance(conn, issue_id, repo, iid):
    rows = _all(conn, "SELECT * FROM acceptances WHERE issue_id=? AND kind='mr_merge' ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END, id", (issue_id,))
    for row in rows:
        if row.get('mr_repo') == repo and int(row.get('mr_iid') or 0) == int(iid): return row
    for row in rows:
        if row.get('mr_repo') is None and row.get('mr_iid') is None and (repo, int(iid)) in _mr_refs_in_text(conn, row.get('title') or ''): return row
    return None
def _ensure_ticket_for_issue(conn, issue, bot_name='Planner', to_bot='Lead', now=None, session_scope=None, request_id=None, chat_id=None, orca_item_id=None, reuse=True):
    _issue_guard(issue, 'working')
    now = now or now_iso()
    if reuse:
        t = _ticket_for_issue(conn, issue['id'])
        if t is not None: return t, False
    tid = _next_id(conn, 'tickets', 'TKT-')
    seq = conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM tickets WHERE issue_id=?', (issue['id'],)).fetchone()[0]
    _insert(conn, 'tickets', {'id': tid, 'issue_id': issue['id'], 'seq': seq, 'from_bot': bot_name, 'to_bot': to_bot, 'title': issue['title'], 'status': 'working', 'wait_kind': None, 'wait_until': None, 'wait_reason': None, 'expected_scope': 'medium', 'orca_item_id': orca_item_id, 'orca_chat_id': chat_id, 'session_scope': session_scope, 'request_id': request_id, 'handoff_msg_id': None, 'latest_note': '', 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
    return _one(conn, 'SELECT * FROM tickets WHERE id=?', (tid,)), True

def _structworker_synthetic_ack(payload, fh):
    if not (isinstance(fh, str) and fh.startswith('structworker_')): return False
    if not isinstance(payload, dict): return False
    if any(payload.get(k) not in (None, False, '', [], {}) for k in ('botRequest', 'botAnswer', 'botRequestNotice', 'outcome', 'requestId', 'request_id')): return False
    objs = [payload]
    if isinstance(payload.get('payload'), dict): objs.append(payload['payload'])
    for obj in objs:
        for key in ('kind', 'ack_kind', 'ackKind', 'type', 'operation'):
            v = obj.get(key)
            if isinstance(v, str) and v.strip().lower().replace('_', '-') == 'synthetic-worker-ack': return True
        for key in ('syntheticAck', 'synthetic_ack', 'syntheticWorkerAck', 'synthetic_worker_ack'):
            if obj.get(key) is True: return True
    return False
def classify_system_job(payload=None, *, from_handle=None, env=None, script=None, is_automation=False, automation_id=None, command=None):
    payload = payload if isinstance(payload, dict) else {}
    env = env if isinstance(env, dict) else {}
    if command and re.match(r'^\s*orca\s+bot\s+item\s+add(?:\s|$)', command):
        return {'system': False, 'label': None, 'reason': None}
    fh = from_handle or payload.get('from') or payload.get('from_handle')
    if _structworker_synthetic_ack(payload, fh):
        return {'system': True, 'label': 'structworker_synthetic_ack', 'reason': 'system_job_whitelisted:structworker_synthetic_ack'}
    if isinstance(fh, str) and fh in SYSTEM_FROM_HANDLES:
        label = SYSTEM_HANDLE_LABELS.get(fh, fh.replace(':', '_').replace('-', '_'))
        return {'system': True, 'label': label, 'reason': f'system_job_whitelisted:{label}'}
    sc = script if script is not None else payload.get('script')
    if isinstance(sc, str) and sc.strip():
        base = os.path.basename(sc.strip())
        if base in SYSTEM_SCRIPT_WHITELIST:
            label = SYSTEM_SCRIPT_WHITELIST[base]
            if base == 'cron_service-a_patrol_gate.py':
                kind = payload.get('kind')
                if kind in ('board', 'ready_mr', 'triage'): label = f'cron_service-a_{kind}'
            return {'system': True, 'label': label, 'reason': f'system_job_whitelisted:{label}'}
    aid = automation_id if automation_id is not None else payload.get('automationId')
    env_aid = env.get('ORCA_AUTOMATION_ID') or env.get('automation_id')
    env_cron = env.get('ORCA_CRON_MODE')
    if fh == 'orca:automation' or is_automation or env.get('is_automation') is True or aid or env_aid or env_cron or payload.get('trigger') == 'scheduled':
        return {'system': True, 'label': 'automation_scheduled_run', 'reason': 'system_job_whitelisted:automation_scheduled_run'}
    return {'system': False, 'label': None, 'reason': None}
def record_system_event(conn, payload=None, *, from_handle=None, env=None, script=None, is_automation=False, automation_id=None, command=None, entity_key=None, dispatch_id=None, event_id=None):
    cls = classify_system_job(payload, from_handle=from_handle, env=env, script=script, is_automation=is_automation, automation_id=automation_id, command=command)
    if not cls['system']:
        return None
    label = cls['label']
    if label == 'structworker_synthetic_ack' and dispatch_id:
        run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,))
        if run is not None and run['verdict'] == 'running':
            with tx(conn):
                newv = 'error' if str((payload or {}).get('state') or (payload or {}).get('status') or '').lower() in ('failed', 'stopped', 'error') else 'ok'
                conn.execute('UPDATE worker_runs SET verdict=?, finished_at=?, summary=? WHERE id=?', (newv, now_iso(), 'structworker synthetic close', run['id']))
            return _outcome(True, None, 'L2', f'worker_run:{dispatch_id}', newv, ['worker_runs'])
    key = entity_key or f'system:{label}:anon-1'
    return _outcome(False, cls['reason'], 'none', key, None, [])
def _acceptance_identity(row):
    if row.get('kind') == 'mr_merge' and row.get('mr_repo') is not None and row.get('mr_iid') is not None:
        return ('mr_merge', str(row.get('mr_repo')), int(row.get('mr_iid')))
    binding = _review_binding_from_row(row)
    if binding is not None:
        return ('review', str(binding.get('dispatch_id') if binding.get('dispatch_id') is not None else ''),
                str(binding.get('stage') or ''), str(binding.get('head_sha') or ''),
                str(binding.get('round') if binding.get('round') is not None else ''),
                str(binding.get('level') or ''), str(binding.get('role') or ''))
    return None
def _acceptance_recency_key(row):
    rid = str((row or {}).get('id') or '')
    m = re.search(r'(\d+)$', rid)
    return (str((row or {}).get('updated_at') or ''), int(m.group(1)) if m else 0, rid)
def _merge_rehome_acceptance(dest, src):
    fields = {}
    d_req = int(dest.get('required') or 0); s_req = int(src.get('required') or 0)
    if s_req > d_req: fields['required'] = s_req
    terminal = ('passed', 'waived')
    d_status = str(dest.get('status') or ''); s_status = str(src.get('status') or '')
    if d_status not in terminal and s_status in terminal and _acceptance_recency_key(src) > _acceptance_recency_key(dest):
        for key in ('status', 'evidence_ref', 'verified_at', 'metrics_json', 'updated_at'):
            if dest.get(key) != src.get(key): fields[key] = src.get(key)
    else:
        if not str(dest.get('evidence_ref') or '').strip() and str(src.get('evidence_ref') or '').strip():
            fields['evidence_ref'] = src.get('evidence_ref')
        if not str(dest.get('metrics_json') or '').strip() and str(src.get('metrics_json') or '').strip():
            fields['metrics_json'] = src.get('metrics_json')
        if d_status in terminal and dest.get('verified_at') in (None, '') and src.get('verified_at') not in (None, ''):
            fields['verified_at'] = src.get('verified_at')
    return fields
def _migrate_rehome_acceptances(conn, from_id, to_id):
    src_rows = _all(conn, 'SELECT * FROM acceptances WHERE issue_id=? ORDER BY id', (from_id,))
    if not src_rows: return False
    dest_rows = _all(conn, 'SELECT * FROM acceptances WHERE issue_id=? ORDER BY id', (to_id,))
    by_ident = {}
    for row in dest_rows:
        ident = _acceptance_identity(row)
        if ident is not None and ident not in by_ident: by_ident[ident] = row['id']
    touched = False
    for src in src_rows:
        ident = _acceptance_identity(src)
        dest_id = by_ident.get(ident) if ident is not None else None
        if dest_id is None:
            conn.execute('UPDATE acceptances SET issue_id=? WHERE id=?', (to_id, src['id']))
            if ident is not None: by_ident[ident] = src['id']
            touched = True
            continue
        dest = _one(conn, 'SELECT * FROM acceptances WHERE id=?', (dest_id,))
        if dest is not None:
            fields = _merge_rehome_acceptance(dest, src)
            if fields: _update(conn, 'acceptances', {'id': dest_id}, fields)
        conn.execute('DELETE FROM acceptances WHERE id=?', (src['id'],))
        touched = True
    return touched
def rehome_misc(conn, from_misc, to_issue, anchor_level='L1', evidence='', audit_log=None):
    _enum('anchor_level', anchor_level, _fs('L1', 'L2', 'L3', 'misc'))
    from_id = str(from_misc); to_id = str(to_issue)
    if from_id.startswith('issue:'): from_id = from_id[6:]
    if to_id.startswith('issue:'): to_id = to_id[6:]
    now = now_iso()
    with tx(conn):
        src = _one(conn, 'SELECT * FROM issues WHERE id=?', (from_id,))
        if src is None: return _outcome(False, 'fk_violation:issue_not_found', anchor_level, from_id, None, [])
        if src.get('rehome_status') == MISC_REHOME_DONE:
            return _outcome(False, 'duplicate_rehome_idempotent', anchor_level, from_id, None, [])
        dst = _one(conn, 'SELECT * FROM issues WHERE id=?', (to_id,))
        if dst is None: return _outcome(False, 'fk_violation:issue_not_found', anchor_level, to_id, None, [])
        try: _issue_guard(dst, 'active')
        except WorkLedgerError as exc: return _outcome(False, str(exc), anchor_level, f'issue:{to_id}', None, [])
        if dst.get('project_id') and _one(conn, 'SELECT kind FROM projects WHERE id=?', (dst['project_id'],))['kind'] == 'inbox':
            return _outcome(False, 'anchor_conflict:target_is_inbox', anchor_level, to_id, None, [])
        touched = set(); ev = evidence or f'rehome:{from_id}->{to_id}'
        links = _all(conn, 'SELECT * FROM issue_mrs WHERE issue_id=?', (from_id,))
        for link in links:
            _link_mr_issue(conn, to_id, link['mr_repo'], link['mr_iid'], link['relation'], anchor_level, ev)
            conn.execute('DELETE FROM issue_mrs WHERE issue_id=? AND mr_repo=? AND mr_iid=?', (from_id, link['mr_repo'], link['mr_iid']))
            touched.add('issue_mrs')
        tickets = _all(conn, 'SELECT * FROM tickets WHERE issue_id=?', (from_id,))
        if tickets:
            max_seq = conn.execute('SELECT COALESCE(MAX(seq),0) FROM tickets WHERE issue_id=?', (to_id,)).fetchone()[0]
            for t in sorted(tickets, key=lambda x: x['seq']):
                max_seq += 1
                conn.execute('UPDATE tickets SET issue_id=?, seq=?, updated_at=? WHERE id=?', (to_id, max_seq, now, t['id']))
            touched.add('tickets')
        n_runs = conn.execute('UPDATE worker_runs SET issue_id=? WHERE issue_id=?', (to_id, from_id)).rowcount
        if n_runs: touched.add('worker_runs')
        if from_id != to_id and _migrate_rehome_acceptances(conn, from_id, to_id):
            touched.add('acceptances')
        conn.execute("UPDATE issues SET status='canceled', rehome_status=?, rehomed_to=?, rehomed_at=?, closed_at=?, updated_at=? WHERE id=?", (MISC_REHOME_DONE, to_id, now, now, now, from_id))
        touched.add('issues')
        new_status = dst['status']
        if dst['status'] == 'open': new_status = 'active'
        conn.execute('UPDATE issues SET status=?, updated_at=? WHERE id=?', (new_status, now, to_id))
        conn.execute('INSERT OR IGNORE INTO ingest_dedupe(dedupe_key,source_channel,entity_key,recorded_at) VALUES(?,?,?,?)', (f'rehome:{from_id}->{to_id}', 'rehome', to_id, now))
        if _audit_enabled(audit_log):
            _audit_record(audit_log, {'ts': now, 'action': 'rehome', 'from_issue_id': from_id, 'to_issue_id': to_id, 'anchor_level': anchor_level, 'evidence': ev})
        return _outcome(True, None, anchor_level, f'issue:{to_id}', new_status, sorted(touched), from_misc=from_id, rehomed_to=to_id)
def record_explicit_item_add(conn, *, title='', item_id=None, project_id=None, milestone_id=None, owner='Planner', chat_id=None, session_id=None, event_id=None, is_automation=False, automation_id=None, bot_name=None, source_channel='c1', audit_log=None):
    text = title or ''
    h = _parse_anchor_text(text); anchors = h.get('anchors') or {}
    if anchors.get('ticket_ids'):
        tid = str(anchors['ticket_ids'][0]); existing = _one(conn, 'SELECT * FROM tickets WHERE id=?', (tid,))
        if existing is not None:
            return _outcome(False, 'duplicate_ticket_prevented', 'L1', f'ticket:{tid}', None, [])
    l1 = _l1_anchor(conn, text, explicit_project_ids=([str(project_id)] if project_id else None), explicit_milestone_ids=([str(milestone_id)] if milestone_id else None))
    bad, ekey = _l1_strict_rejection(l1)
    if bad:
        return _outcome(False, bad, 'L1', ekey or l1.get('entity_key'), None, [])
    proj = l1.get('project'); ms = l1.get('milestone')
    now = now_iso()
    with tx(conn):
        if event_id and _dedupe_get(conn, f'item_add:{event_id}'):
            return _outcome(False, 'duplicate_idempotency_key', 'L1', None, None, [])
        iid = str(item_id) if item_id is not None else (str(l1['issue']['id']) if l1.get('issue') else None)
        existing = _one(conn, 'SELECT * FROM issues WHERE id=?', (iid,)) if iid else None
        if existing is None:
            if iid is None: iid = _next_id(conn, 'issues', 'ISS-')
            if proj is None:
                proj_id = inbox_project_id(conn); rehome = 1; rehome_status = MISC_REHOME_PENDING
            else:
                proj_id = proj['id']; rehome = 1 if proj.get('kind') == 'inbox' else 0; rehome_status = MISC_REHOME_PENDING if rehome else None
            _insert(conn, 'issues', {'id': iid, 'project_id': proj_id, 'milestone_id': ms['id'] if ms else None, 'title': text, 'summary': '', 'status': 'open', 'remote_issue_ref': None, 'owner_card_item_id': int(item_id) if item_id is not None and str(item_id).isdigit() else None, 'rehome_candidate': rehome, 'rehome_status': rehome_status, 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
            row = _one(conn, 'SELECT * FROM issues WHERE id=?', (iid,))
        else:
            row = existing
        targets = ['issues']
        if ms is not None:
            conn.execute('UPDATE projects SET updated_at=? WHERE id=?', (now, proj['id']))
            conn.execute('UPDATE milestones SET updated_at=? WHERE id=?', (now, ms['id']))
            targets += ['projects', 'milestones']
        if event_id: _dedupe_put(conn, f'item_add:{event_id}', source_channel, f'issue:{iid}', now)
        return _outcome(True, None, 'L1', f'issue:{iid}', row['status'], targets, issue=row)
def record_ticket_create(conn, *, issue_id=None, from_bot='Planner', to_bot='Lead', title='', status='working', wait_kind=None, wait_until=None, wait_reason=None, expected_scope='medium', ticket_id=None, session_scope=None, request_id=None, orca_chat_id=None, orca_item_id=None, latest_note='', dedupe_key=None, source_channel='c1'):
    text = title or ''
    _tk_exists = ticket_id is not None and _one(conn, 'SELECT id FROM tickets WHERE id=?', (str(ticket_id),)) is not None
    l1 = _l1_anchor(conn, text, explicit_issue_ids=([str(issue_id)] if issue_id is not None else None), explicit_ticket_ids=([str(ticket_id)] if _tk_exists else None))
    bad, ekey = _l1_strict_rejection(l1)
    if bad: return _outcome(False, bad, 'L1', ekey or l1.get('entity_key'), None, [])
    issue = l1.get('issue')
    if issue is None: return _outcome(False, 'fk_violation:issue_not_found', 'L1', l1.get('entity_key'), None, [])
    err = _guard_outcome(issue, 'working' if status == 'closed' else status, 'L1')
    if err: return err
    try: wait_kind = _ticket_wait(status, wait_kind) if status == 'waiting' else None
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L1', l1.get('entity_key'), None, [])
    _enum('expected_scope', expected_scope, EXPECTED_SCOPES)
    if status != 'waiting': wait_until = wait_reason = None
    now = now_iso()
    with tx(conn):
        if dedupe_key and _dedupe_get(conn, dedupe_key):
            return _outcome(False, 'duplicate_idempotency_key', 'L1', l1.get('entity_key'), None, [])
        existing = None
        if ticket_id is not None: existing = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),))
        if existing is None and (request_id or session_scope or orca_item_id is not None):
            conds = []; params = [issue['id']]
            if request_id: conds.append('request_id=?'); params.append(request_id)
            if session_scope: conds.append('session_scope=?'); params.append(session_scope)
            if orca_item_id is not None: conds.append('orca_item_id=?'); params.append(int(orca_item_id))
            if conds:
                existing = _one(conn, f"SELECT * FROM tickets WHERE issue_id=? AND ({' OR '.join(conds)}) ORDER BY id LIMIT 1", params)
        if existing is not None:
            tid = existing['id']
            extra = {'from_bot': from_bot, 'to_bot': to_bot, 'title': text or existing['title']}
            if latest_note: extra['latest_note'] = latest_note
            for k, v in (('session_scope', session_scope), ('request_id', request_id), ('orca_chat_id', orca_chat_id), ('orca_item_id', orca_item_id)):
                if v is not None: extra[k] = v
            try:
                row = _transition_ticket(conn, existing, status, wait_kind=(wait_kind if status == 'waiting' else _UNSET), wait_until=wait_until, wait_reason=wait_reason, extra=extra, now=now, wait_default='in_flight')
            except WorkLedgerError as exc:
                return _outcome(False, str(exc), 'L1', f'ticket:{tid}', None, [])
            anchor = 'L1' if (l1.get('ticket') or l1.get('issue')) else 'L2'
            if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'ticket:{tid}', now)
            return _outcome(True, None, anchor, f'ticket:{tid}', row['status'], ['tickets'])
        tid = str(ticket_id) if ticket_id is not None else _next_id(conn, 'tickets', 'TKT-')
        seq = conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM tickets WHERE issue_id=?', (issue['id'],)).fetchone()[0]
        _insert(conn, 'tickets', {'id': tid, 'issue_id': issue['id'], 'seq': seq, 'from_bot': from_bot, 'to_bot': to_bot, 'title': text or issue['title'], 'status': status, 'wait_kind': wait_kind, 'wait_until': wait_until, 'wait_reason': wait_reason, 'expected_scope': expected_scope, 'orca_item_id': orca_item_id, 'orca_chat_id': orca_chat_id, 'session_scope': session_scope, 'request_id': request_id, 'handoff_msg_id': None, 'latest_note': latest_note, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': now if status == 'closed' else None})
        if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'ticket:{tid}', now)
        row = _one(conn, 'SELECT * FROM tickets WHERE id=?', (tid,))
        anchor = 'L1' if l1.get('ticket') else 'L2'
        return _outcome(True, None, anchor, f'ticket:{tid}', row['status'], ['tickets'])
def record_handoff(conn, *, from_bot='Planner', to_bot='Lead', subject='', body='', text=None, item_id=None, issue_id=None, ticket_id=None, chat_id=None, session_id=None, message_id=None, dispatch_id=None, dedupe_key=None, source_channel='c2', model='', action=None, scope=None, audit_log=None, ts=None, handoff_link=True):
    full = text if text is not None else ((subject or '') + '\n' + (body or ''))
    h = _parse_anchor_text(full); headers = h
    l1 = _l1_anchor(conn, full, explicit_issue_ids=([str(issue_id)] if issue_id is not None else None), explicit_ticket_ids=([str(ticket_id)] if ticket_id is not None else None))
    diags = l1.get('diagnostics') or []
    diag_kw = {'anchor_diagnostics': diags} if diags else {}
    if l1.get('conflict'):
        return _outcome(False, l1['conflict'], 'L1', l1.get('entity_key'), None, [], **diag_kw)
    now = ts or now_iso()
    dedupe_entity = f'dedupe:{dedupe_key}' if dedupe_key else None
    with tx(conn):
        if dedupe_key and _dedupe_get(conn, dedupe_key):
            return _outcome(False, 'duplicate_idempotency_key', 'L2', dedupe_entity, None, [], **diag_kw)
        rollover = protocols.parse_rollover_relay(full)
        anchor = _resolve_anchor(conn, text=full, item_id=item_id, ticket_id=(l1.get('ticket')['id'] if l1.get('ticket') else ticket_id), issue_id=(l1.get('issue')['id'] if l1.get('issue') else issue_id), dispatch_id=dispatch_id, chat_id=chat_id, allow_misc=True, misc_key=f'misc:handoff:{message_id or item_id or "unknown"}')
        if anchor.get('conflict'):
            return _outcome(False, anchor['conflict'], 'L1', anchor.get('entity_key'), None, [], **diag_kw)
        issue = anchor.get('issue'); ticket = anchor.get('ticket')
        if ticket is None and issue is not None: ticket = _ticket_for_issue(conn, issue['id'])
        if issue is not None:
            err = _guard_outcome(issue, 'working', anchor.get('level', 'L2'))
            if err: return err
        if ticket is None and issue is not None:
            try: ticket, _ = _ensure_ticket_for_issue(conn, issue, bot_name=from_bot, to_bot=to_bot, now=now, chat_id=chat_id, orca_item_id=item_id)
            except WorkLedgerError as exc: return _outcome(False, str(exc), anchor.get('level', 'L2'), anchor.get('entity_key'), None, [], **diag_kw)
        if ticket is None:
            return _outcome(False, 'anchor_conflict:no_ticket_target', anchor.get('level', 'none'), None, None, [], **diag_kw)
        targets = []
        if rollover:
            rid = None
            m = re.search(r'reply\s+--id\s+([^\s]+)', full)
            if m: rid = m.group(1).strip('"\'')
            extra = {'latest_note': (subject or body or full)[:500]}
            if rid: extra['handoff_msg_id'] = rid
            elif message_id and (handoff_link or not ticket.get('handoff_msg_id')): extra['handoff_msg_id'] = str(message_id)
            if chat_id: extra['orca_chat_id'] = chat_id
            if session_id: extra['session_scope'] = session_id
            try: row = _transition_ticket(conn, ticket, 'handed_off', extra=extra, now=now)
            except WorkLedgerError as exc: return _outcome(False, str(exc), anchor.get('level', 'L2'), f'ticket:{ticket["id"]}', None, [], **diag_kw)
            targets.append('tickets')
            if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'ticket:{ticket["id"]}', now)
            return _outcome(True, None, anchor.get('level', 'L2'), dedupe_entity or f'ticket:{row["id"]}', row['status'], targets, **diag_kw)
        actions = headers.get('actions') or ([] if action is None else [action])
        act = actions[0] if actions else None
        scopes = headers.get('scopes') or ([] if scope is None else [scope])
        sc = scopes[0] if scopes else 'medium'
        if act and act not in WORKER_ACTIONS: act = None
        if sc not in EXPECTED_SCOPES: sc = 'medium'
        note = (subject or body or full)[:500]
        if ticket['status'] == 'closed' and act:
            return _outcome(False, 'illegal_state_transition:closed->working', 'L2', f'ticket:{ticket["id"]}', None, [], **diag_kw)
        target = 'closed' if ticket['status'] == 'closed' else 'working'
        extra = {'latest_note': note}
        if message_id and (handoff_link or not ticket.get('handoff_msg_id')): extra['handoff_msg_id'] = str(message_id)
        try: _transition_ticket(conn, ticket, target, extra=extra, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [], **diag_kw)
        targets.append('tickets')
        if act:
            rid = _next_id(conn, 'worker_runs', 'RUN-')
            _insert(conn, 'worker_runs', {'id': rid, 'ticket_id': ticket['id'], 'issue_id': issue['id'] if issue else ticket['issue_id'], 'dispatch_id': None, 'bot_name': to_bot or 'Lead', 'action': act, 'review_level': None, 'model': model or '', 'effort': None, 'round_no': 1, 'review_round': None, 'head_sha': '', 'stage': 'handoff', 'resumed_from': None, 'attempt_no': 1, 'p0': None, 'p1': None, 'p2_count': None, 'blocking': None, 'session_scope': session_id, 'dedupe_key': dedupe_key, 'verdict': 'running', 'summary': note, 'metrics_json': None, 'started_at': now, 'finished_at': None})
            targets.append('worker_runs')
        if issue is not None:
            if issue['status'] == 'open':
                conn.execute("UPDATE issues SET status='active', updated_at=? WHERE id=?", (now, issue['id'])); targets.append('issues')
            for repo, iid in _mr_refs_in_text(conn, full):
                mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
                if mr is not None:
                    _link_mr_issue(conn, issue['id'], mr['repo'], mr['iid'], 'deliverable', 'L1', f'handoff:{message_id or "text"}')
                    targets.append('issue_mrs')
        if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'ticket:{ticket["id"]}', now)
        row = _one(conn, 'SELECT * FROM tickets WHERE id=?', (ticket['id'],))
        lvl = 'L1' if (l1.get('issue') or l1.get('ticket')) else anchor.get('level', 'L2')
        if dedupe_entity:
            return _outcome(True, None, lvl, dedupe_entity, row['status'], targets, **diag_kw)
        if l1.get('issue') is not None and l1.get('ticket') is not None:
            irow = _one(conn, 'SELECT * FROM issues WHERE id=?', (l1['issue']['id'],))
            return _outcome(True, None, 'L1', f'issue:{irow["id"]}', irow['status'], targets, **diag_kw)
        return _outcome(True, None, lvl, f'ticket:{row["id"]}', row['status'], targets, **diag_kw)
def record_worker_start(conn, *, item_id=None, ticket_id=None, issue_id=None, dispatch_id=None, bot_name='Lead', action='A2', model='', effort=None, review_level=None, followup_of=None, resume=None, attempt_no=1, resumed_from=None, round_no=1, stage='', head_sha='', chat_id=None, session_id=None, dedupe_key=None, source_channel='c2', ts=None, audit_log=None, reopen=False, reason=None):
    now = ts or now_iso()
    try: _enum('worker action', action, WORKER_ACTIONS)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
    with tx(conn):
        if dedupe_key and _dedupe_get(conn, dedupe_key):
            return _outcome(False, 'duplicate_idempotency_key', 'L2', f'worker_run:{dispatch_id}', None, [])
        anchor = _resolve_anchor(conn, item_id=item_id, ticket_id=ticket_id, issue_id=issue_id, chat_id=chat_id, allow_misc=False)
        issue = anchor.get('issue'); ticket = anchor.get('ticket')
        if issue is None and ticket is None:
            return _outcome(False, 'fk_violation:issue_not_found', anchor.get('level', 'L2'), None, None, [])
        if issue is not None:
            err = _guard_outcome(issue, 'working', anchor.get('level', 'L2'))
            if err: return err
        targets = []
        if ticket is None and issue is not None:
            try: ticket, _ = _ensure_ticket_for_issue(conn, issue, bot_name=bot_name, to_bot=bot_name, now=now, orca_item_id=item_id)
            except WorkLedgerError as exc: return _outcome(False, str(exc), anchor.get('level', 'L2'), anchor.get('entity_key'), None, [])
            targets.append('tickets')
        if ticket is not None:
            if ticket['status'] == 'closed':
                try: _transition_ticket(conn, ticket, 'working', reopen=reopen, reason=reason, audit_log=audit_log, now=now, extra={'latest_note': f'reopen for worker-start {dispatch_id or ""}'.strip()})
                except WorkLedgerError as exc: return _outcome(False, str(exc), anchor.get('level', 'L2'), f'ticket:{ticket["id"]}', None, [])
                targets.append('tickets')
            elif ticket['status'] in ('waiting', 'needs_you', 'handed_off'):
                try: _transition_ticket(conn, ticket, 'working', now=now)
                except WorkLedgerError as exc: return _outcome(False, str(exc), anchor.get('level', 'L2'), f'ticket:{ticket["id"]}', None, [])
                targets.append('tickets')
        existing = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,)) if dispatch_id else None
        if existing is not None:
            if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'worker_run:{dispatch_id}', now)
            return _outcome(True, None, anchor.get('level', 'L2'), f'worker_run:{dispatch_id}', existing['verdict'], targets)
        rid = _next_id(conn, 'worker_runs', 'RUN-')
        eff_resumed = resumed_from if resumed_from is not None else (resume if resume is not None else followup_of)
        eff_attempt = _int_pos('attempt_no', attempt_no)
        _insert(conn, 'worker_runs', {'id': rid, 'ticket_id': ticket['id'] if ticket else None, 'issue_id': issue['id'] if issue else None, 'dispatch_id': dispatch_id, 'bot_name': bot_name, 'action': action, 'review_level': review_level, 'model': model or '', 'effort': effort, 'round_no': _int_pos('round_no', round_no), 'review_round': (_int_pos('round_no', round_no) if review_level is not None else None), 'head_sha': head_sha or '', 'stage': stage or '', 'resumed_from': eff_resumed, 'attempt_no': eff_attempt, 'p0': None, 'p1': None, 'p2_count': None, 'blocking': None, 'session_scope': session_id, 'dedupe_key': dedupe_key, 'verdict': 'running', 'summary': None, 'metrics_json': None, 'started_at': now, 'finished_at': None})
        targets.append('worker_runs')
        if dedupe_key: _dedupe_put(conn, dedupe_key, source_channel, f'worker_run:{dispatch_id or rid}', now)
        return _outcome(True, None, anchor.get('level', 'L2'), f'worker_run:{dispatch_id or rid}', 'running', targets)
def _review_metrics(row):
    try:
        obj = json.loads((row or {}).get('metrics_json') or '{}')
        return obj if isinstance(obj, dict) else {}
    except (TypeError, ValueError):
        return {}
def _merge_wl_metrics(raw, updates=None):
    try:
        obj = json.loads(raw or '{}') if not isinstance(raw, dict) else dict(raw)
    except (TypeError, ValueError):
        obj = {}
    if not isinstance(obj, dict): obj = {}
    if isinstance(updates, dict): obj.update(updates)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
def _review_binding_from_row(row):
    if row is None: return None
    binding = _review_metrics(row).get('review_binding')
    return binding if isinstance(binding, dict) else None
_REVIEW_STAGE_RANK = {'start': 1, 'find': 1, 'verify': 2, 'slim-final': 3, 'local-light': 4}
def _review_binding_order(binding, created_at='', rowid=0):
    b = binding if isinstance(binding, dict) else {}
    try: rnd = int(b.get('round') or 0)
    except (TypeError, ValueError): rnd = 0
    ts = str(b.get('bound_at') or created_at or '')
    return (rnd, _REVIEW_STAGE_RANK.get(str(b.get('stage') or ''), 0), ts, int(rowid or 0))
def _review_acceptance_find(conn, issue_id):
    if issue_id is None: return None
    rows = _all(conn, "SELECT rowid AS _rowid, * FROM acceptances WHERE issue_id=? AND kind='deliverable' ORDER BY rowid", (str(issue_id),))
    rows = [row for row in rows if _review_binding_from_row(row) is not None]
    if not rows: return None
    best = max(rows, key=lambda row: _review_binding_order(_review_binding_from_row(row), row.get('created_at'), row.get('_rowid')))
    best.pop('_rowid', None)
    return best
def _review_acceptance_blocks_adopt(row, binding, incoming_at):
    current = _review_binding_from_row(row)
    if current is None: return False
    cur_d = str(current.get('dispatch_id') if current.get('dispatch_id') is not None else '')
    inc_d = str(binding.get('dispatch_id') if binding.get('dispatch_id') is not None else '')
    if cur_d == inc_d: return False
    return _review_binding_order(current, current.get('bound_at') or row.get('created_at')) >= _review_binding_order(binding, binding.get('bound_at') or incoming_at)
def _review_binding_for_run(run, dispatch_id=None, stage=None, round_no=None):
    rnd = round_no if round_no is not None else (run.get('review_round') if run.get('review_round') is not None else run.get('round_no'))
    stage_val = stage if stage is not None else run.get('stage')
    dispatch_val = dispatch_id if dispatch_id is not None else (run.get('dispatch_id') or run.get('id'))
    return {'dispatch_id': str(dispatch_val) if dispatch_val not in (None, '') else None,
            'stage': str(stage_val or ''), 'head_sha': str(run.get('head_sha') or ''),
            'round': int(rnd or 1), 'level': str(run.get('review_level') or ''), 'role': str(run.get('action') or ''),
            'bound_at': str(run.get('started_at') or now_iso())}
def _review_binding_match(current, target):
    if not isinstance(current, dict) or not isinstance(target, dict): return False
    cur_d = str(current.get('dispatch_id') if current.get('dispatch_id') is not None else '')
    tgt_d = str(target.get('dispatch_id') if target.get('dispatch_id') is not None else '')
    if cur_d != tgt_d: return False
    if str(current.get('head_sha') or '') != str(target.get('head_sha') or ''): return False
    if str(current.get('round') or '') != str(target.get('round') or ''): return False
    cur_s = str(current.get('stage') or ''); tgt_s = str(target.get('stage') or '')
    if cur_s != tgt_s and not (cur_s == '' and tgt_s != ''): return False
    return True
def _review_evidence(binding, verdict_data=None, event_kind=None):
    p0 = p1 = p2 = None; blocking = None
    if isinstance(verdict_data, dict):
        p0 = int(verdict_data.get('p0', 0) or 0); p1 = int(verdict_data.get('p1', 0) or 0)
        p2 = int(verdict_data.get('p2_count', 0) or 0); blocking = bool(verdict_data.get('blocking'))
    ev = (f'review:dispatch={binding.get("dispatch_id") or ""};level={binding.get("level") or ""};'
          f'round={binding.get("round") or 1};stage={binding.get("stage") or ""};head={binding.get("head_sha") or ""};'
          f'p0={p0 if p0 is not None else ""};p1={p1 if p1 is not None else ""};'
          f'blocking={str(blocking).lower() if blocking is not None else ""};p2={p2 if p2 is not None else ""}')
    if event_kind: ev += f';event={event_kind}'
    return ev
def _review_acceptance_upsert(conn, issue_id, *, binding, status, verdict_data=None, event_kind='verdict', acceptance_id=None, now=None, title_hint=None):
    if issue_id is None: return None, None
    now = now or now_iso()
    existing = _review_acceptance_find(conn, issue_id)
    metrics_obj = dict(verdict_data) if isinstance(verdict_data, dict) else {}
    b = dict(binding)
    prev_b = _review_binding_from_row(existing) if existing is not None else None
    if prev_b is not None and _review_binding_match(prev_b, b) and prev_b.get('bound_at'):
        b['bound_at'] = prev_b['bound_at']
    else:
        b['bound_at'] = b.get('bound_at') or now
    binding = b
    metrics_obj['review_binding'] = dict(binding)
    metrics_obj['review_event'] = {'kind': event_kind, 'status': status, 'dispatch_id': binding.get('dispatch_id'),
                                   'stage': binding.get('stage'), 'head_sha': binding.get('head_sha'),
                                   'round': binding.get('round'), 'level': binding.get('level'), 'role': binding.get('role')}
    if status == 'pending':
        metrics_obj.setdefault('stage', binding.get('stage'))
        metrics_obj.setdefault('status', 'pending')
    metrics = json.dumps(metrics_obj, ensure_ascii=False, sort_keys=True)
    evidence = _review_evidence(binding, verdict_data if status in ('passed', 'failed', 'waived') else None,
                                event_kind if status == 'waived' else None)
    level = binding.get('level') or 'L3'; rnd = binding.get('round') or 1; stage = binding.get('stage') or ''
    title = title_hint or f'Review {level} round {rnd} {stage} {status}'.replace('  ', ' ').strip()
    criteria = '0 P0 / 0 P1 / no blocking review findings'
    if existing is not None:
        verified_at = None
        if status == 'passed':
            if existing.get('status') == 'passed' and existing.get('verified_at') and _review_binding_match(_review_binding_from_row(existing), binding):
                verified_at = existing['verified_at']
            else:
                verified_at = now
        fields = {'title': title, 'criteria': criteria, 'status': status, 'metrics_json': metrics,
                  'evidence_ref': evidence, 'verified_at': verified_at, 'updated_at': now}
        changed = any(existing.get(k) != v for k, v in fields.items() if k != 'updated_at')
        if changed: _update(conn, 'acceptances', {'id': existing['id']}, fields)
        return existing['id'], ('acceptances' if changed else None)
    aid = acceptance_id or _next_id(conn, 'acceptances', 'ACC-')
    _insert(conn, 'acceptances', {'id': aid, 'issue_id': str(issue_id), 'milestone_id': None, 'kind': 'deliverable',
                                  'title': title, 'criteria': criteria, 'status': status, 'required': 1,
                                  'mr_repo': None, 'mr_iid': None, 'baseline_a': None, 'measured_b': None,
                                  'metrics_json': metrics, 'evidence_ref': evidence, 'due_at': None,
                                  'created_at': now, 'updated_at': now,
                                  'verified_at': now if status == 'passed' else None})
    return aid, 'acceptances'
def _validate_review_expect(expect, run, verdict_data):
    if not isinstance(expect, dict): return None
    run_round = run['review_round'] if run['review_round'] is not None else run['round_no']
    for key, actual in (('head_sha', run['head_sha']), ('round', run_round), ('stage', run['stage']),
                        ('role', run['action']), ('level', run['review_level'])):
        want = expect.get(key)
        if want in (None, ''): continue
        same = str(want).upper() == str(actual or '').upper() if key == 'role' else str(want) == str(actual or '')
        if not same: return 'review_identity_conflict'
    if isinstance(verdict_data, dict) and verdict_data.get('stage') and expect.get('stage') and str(verdict_data['stage']) != str(expect['stage']):
        return 'review_identity_conflict'
    return None
def record_worker_done(conn, *, dispatch_id=None, run_id=None, outcome='succeeded', report_path=None, verdict_data=None, task_id=None, lifecycle_rejection=False, duplicate_done=False, acceptance_id=None, summary=None, source_channel='c2', ts=None, expect=None):
    now = ts or now_iso()
    with tx(conn):
        run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,)) if dispatch_id else (_one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run_id,)) if run_id else None)
        if run is None:
            return _outcome(False, 'run_not_found', 'L2', f'worker_run:{dispatch_id}' if dispatch_id else None, None, [])
        ent = f'worker_run:{dispatch_id or run["id"]}'
        conflict = _validate_review_expect(expect, run, verdict_data)
        if conflict:
            return _outcome(False, conflict, 'L2', ent, run['verdict'], [])
        if isinstance(verdict_data, dict) and verdict_data.get('stage') and run.get('stage') and str(verdict_data['stage']) != str(run['stage']):
            return _outcome(False, 'review_identity_conflict', 'L2', ent, run['verdict'], [])
        if outcome in ('failed', 'error', 'stopped', 'timeout', 'canceled'): verdict = 'error'
        elif outcome == 'blocked': verdict = 'blocked'
        elif outcome == 'paused': verdict = 'paused'
        else: verdict = 'ok'
        finished = run['verdict'] != 'running'
        ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (run['ticket_id'],)) if run.get('ticket_id') else None
        issue_id = run.get('issue_id') or (ticket['issue_id'] if ticket else None)
        effective_stage = run.get('stage') or (verdict_data.get('stage') if isinstance(verdict_data, dict) else '') or ''
        target_binding = _review_binding_for_run(run, dispatch_id=dispatch_id or run.get('dispatch_id') or run['id'], stage=effective_stage)
        existing_acc = _review_acceptance_find(conn, issue_id)
        stale = False
        if isinstance(verdict_data, dict) and existing_acc is not None:
            current_binding = _review_binding_from_row(existing_acc)
            if current_binding is not None and not _review_binding_match(current_binding, target_binding):
                stale = True
        if finished and not isinstance(verdict_data, dict):
            if lifecycle_rejection:
                return _outcome(False, 'lifecycle_rejection_already_finished', 'L2', ent, None, [])
            return _outcome(False, 'duplicate_worker_done', 'L2', ent, None, [])
        if stale:
            if finished:
                return _outcome(True, None, 'L2', ent, run['verdict'], [], stale_acceptance=True)
            fields = {'verdict': verdict, 'finished_at': now,
                      'summary': summary if summary is not None else (f'report:{report_path}' if report_path else None)}
            _update(conn, 'worker_runs', {'id': run['id']}, fields)
            if verdict == 'ok' and task_id and ticket is not None:
                _update(conn, 'tickets', {'id': ticket['id']}, {'latest_note': f'worker_done task={task_id}', 'updated_at': now})
                return _outcome(True, None, 'L2', ent, verdict, ['worker_runs', 'tickets'], stale_acceptance=True)
            return _outcome(True, None, 'L2', ent, verdict, ['worker_runs'], stale_acceptance=True)
        targets = ['worker_runs']
        fields = {'verdict': verdict, 'finished_at': run.get('finished_at') if finished else now,
                  'summary': summary if summary is not None else (f'report:{report_path}' if report_path else None)}
        p0 = p1 = p2 = 0; blocking = False
        if isinstance(verdict_data, dict):
            p0 = int(verdict_data.get('p0', 0) or 0); p1 = int(verdict_data.get('p1', 0) or 0)
            p2 = int(verdict_data.get('p2_count', 0) or 0); blocking = bool(verdict_data.get('blocking'))
            fields.update(p0=p0, p1=p1, p2_count=p2, blocking=1 if blocking else 0,
                          metrics_json=_merge_wl_metrics(run.get('metrics_json'), verdict_data))
            if verdict_data.get('stage'): fields['stage'] = verdict_data['stage']
        _update(conn, 'worker_runs', {'id': run['id']}, fields)
        run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run['id'],))
        if isinstance(verdict_data, dict):
            passed = (not blocking and p0 == 0 and p1 == 0)
            bind = _review_binding_for_run(run, dispatch_id=dispatch_id or run.get('dispatch_id') or run['id'],
                                           stage=run.get('stage') or verdict_data.get('stage') or '')
            aid, tbl = _review_acceptance_upsert(conn, issue_id, binding=bind,
                                                 status='passed' if passed else 'failed', verdict_data=verdict_data,
                                                 event_kind='verdict', acceptance_id=acceptance_id, now=now)
            if tbl: targets.append(tbl)
            if passed and p2 > 0 and ticket is not None:
                note = f'review verdict p0=0 p1=0 p2={p2}'
                if ticket.get('latest_note') != note:
                    _update(conn, 'tickets', {'id': ticket['id']}, {'latest_note': note, 'updated_at': now})
                    targets.append('tickets')
        elif verdict == 'ok' and task_id and ticket is not None:
            _update(conn, 'tickets', {'id': ticket['id']}, {'latest_note': f'worker_done task={task_id}', 'updated_at': now}); targets.append('tickets')
        return _outcome(True, None, 'L2', ent, verdict, targets)
def record_escalation(conn, *, dispatch_id=None, ticket_id=None, issue_id=None, item_id=None, category=None, text='', chat_id=None, session_id=None, from_bot=None, event_id=None, source_channel='c2', ts=None):
    now = ts or now_iso()
    with tx(conn):
        run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,)) if dispatch_id else None
        ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),)) if ticket_id is not None else (_one(conn, 'SELECT * FROM tickets WHERE id=?', (run['ticket_id'],)) if run and run.get('ticket_id') else None)
        if ticket is None:
            anchor = _resolve_anchor(conn, item_id=item_id, issue_id=issue_id, dispatch_id=dispatch_id, chat_id=chat_id, allow_misc=False)
            ticket = anchor.get('ticket')
        if ticket is None:
            return _outcome(False, 'anchor_conflict:no_ticket_target', 'L2', f'worker_run:{dispatch_id}' if dispatch_id else None, None, [])
        note = f'escalation:{category or ""} {text}'.strip()[:500]
        run_running = run is not None and run['verdict'] == 'running'
        newv = 'blocked' if category == 'blocked' else 'error'
        try: _transition_ticket(conn, ticket, 'needs_you', extra={'latest_note': note}, now=now)
        except WorkLedgerError as exc:
            if not str(exc).startswith('illegal_state_transition:'):
                return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
            if run is None:
                return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
            ent = f'worker_run:{dispatch_id or run["id"]}'
            if run_running:
                conn.execute('UPDATE worker_runs SET verdict=?, finished_at=?, summary=? WHERE id=?', (newv, now, note, run['id']))
                return _outcome(True, None, 'L2', ent, newv, ['worker_runs'], ticket_status=ticket['status'], run_running=True)
            return _outcome(True, None, 'L2', ent, run['verdict'], [], ticket_status=ticket['status'], run_running=False)
        targets = []; ent = f'ticket:{ticket["id"]}'; status = 'needs_you'; anchor_level = 'L2'
        run_was_running = False
        if run is not None:
            if run_running:
                run_was_running = True
                conn.execute('UPDATE worker_runs SET verdict=?, finished_at=?, summary=? WHERE id=?', (newv, now, f'escalation:{category or ""} {text}'.strip(), run['id']))
                ent = f'worker_run:{dispatch_id or run["id"]}'; status = newv; targets.append('worker_runs')
            else:
                conn.execute('UPDATE worker_runs SET summary=?, metrics_json=? WHERE id=?', (f'escalation:{category or ""} {text}'.strip(), _merge_wl_metrics(run.get('metrics_json'), {'escalation_category': category}), run['id']))
                targets.append('worker_runs')
        targets.append('tickets')
        return _outcome(True, None, anchor_level, ent, status, targets, ticket_status='needs_you', run_running=run_was_running)

def _adoptable_generic_dispatch_run(row, *, level, rn, stage, head_sha, issue, ticket):
    if row is None: return False
    dk = str(row.get('dedupe_key') or '')
    if not dk.startswith('dispatch:') or dk.startswith('review_launch:'): return False
    old_level = row.get('review_level')
    if old_level not in (None, '') and str(old_level) != str(level): return False
    old_rnd = row.get('review_round')
    if old_rnd is not None and str(old_rnd) != str(rn): return False
    old_head = str(row.get('head_sha') or '')
    new_head = str(head_sha or '')
    if old_head and old_head != new_head: return False
    if issue is not None and row.get('issue_id') not in (None, '') and str(row.get('issue_id')) != str(issue['id']): return False
    if ticket is not None and row.get('ticket_id') not in (None, '') and str(row.get('ticket_id')) != str(ticket['id']): return False
    old_stage = str(row.get('stage') or '')
    new_stage = str(stage or '')
    if old_stage and old_stage not in WORKER_ACTIONS and old_stage != new_stage: return False
    return True
def record_review_launch_start(conn, *, repo='', mr_iid=None, level='L3', round_no=1, action='A3', scope='medium', head_sha='', stage='', ticket_id=None, issue_id=None, dispatch_id=None, model='', effort=None, bot_name='Lead', chat_id=None, session_id=None, owner_override=False, dry_run=False, event_id=None, source_channel='c2', ts=None, item_id=None, acceptance_id=None, exempt=False, review_none=False, verdict=None, metrics_json=None):
    try:
        _enum('review_level', level, REVIEW_LEVELS); _enum('worker action', action, WORKER_ACTIONS); _enum('expected_scope', scope, EXPECTED_SCOPES)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
    try: rn = _int_pos('round_no', round_no)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
    mr_ent = f'mr:{repo}#{mr_iid}' if repo and mr_iid is not None else (f'mr:{repo}' if repo else None)
    waiver = bool(exempt or review_none or level == 'none')
    if rn > 3 and not owner_override and not waiver:
        return _outcome(False, 'review_round_cap_exceeded', 'L2', mr_ent, None, [])
    now = ts or now_iso()
    extra_metrics = {}
    if isinstance(metrics_json, dict): extra_metrics = dict(metrics_json)
    elif isinstance(metrics_json, str) and metrics_json.strip():
        try:
            _pm = json.loads(metrics_json); extra_metrics = _pm if isinstance(_pm, dict) else {}
        except (TypeError, ValueError): extra_metrics = {}
    with tx(conn):
        issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (str(issue_id),)) if issue_id is not None else None
        ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),)) if ticket_id is not None else None
        if ticket is not None and issue is None: issue = _issue_for_ticket(conn, ticket)
        if issue is None and ticket is None and item_id is not None:
            issue = _resolve_issue_by_item(conn, item_id)
        if issue is not None and ticket is None: ticket = _ticket_for_issue(conn, issue['id'])
        if issue is None and repo and mr_iid is not None:
            ids = _mr_issue_ids(conn, repo, mr_iid)
            if len(ids) == 1: issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (ids[0],)); ticket = _ticket_for_issue(conn, issue['id'])
        if waiver:
            event_kind = 'exempt' if exempt else 'review_none'
            if issue is None:
                return _outcome(False, None, 'L1', None, 'waived', [])
            binding = {'dispatch_id': str(dispatch_id) if dispatch_id else None,
                       'stage': str(stage or action or ''), 'head_sha': str(head_sha or ''),
                       'round': rn, 'level': str(level or ''), 'role': str(action or ''), 'bound_at': now}
            wd = dict(extra_metrics)
            if isinstance(verdict, dict): wd.update(verdict)
            aid, _ = _review_acceptance_upsert(conn, issue['id'], binding=binding, status='waived',
                                               verdict_data=wd or None,
                                               event_kind=event_kind, acceptance_id=acceptance_id, now=now)
            if aid is None: return _outcome(False, None, 'L1', None, 'waived', [])
            return _outcome(True, None, 'L1', f'acceptance:{aid}', 'waived', ['acceptances'])
        issue_key = issue['id'] if issue is not None else (str(issue_id) if issue_id is not None else '')
        mr_key = f'{repo}#{mr_iid}' if repo and mr_iid is not None else str(repo or '')
        dkey = f'review_launch:{mr_key}:{issue_key}:{level}:R{rn}:{stage}:{action}:{bot_name}:{head_sha or ""}'
        hist_prefix = dkey + ':A'
        hist = _all(conn, 'SELECT rowid AS _rowid, * FROM worker_runs WHERE dedupe_key=? OR substr(dedupe_key,1,?)=? ORDER BY attempt_no, _rowid', (dkey, len(hist_prefix), hist_prefix))
        max_attempt = max([int(r.get('attempt_no') or 1) for r in hist] or [0])
        existing = None
        if dispatch_id: existing = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (dispatch_id,))
        if existing is None and not dispatch_id and hist:
            latest = hist[-1]
            if latest.get('verdict') != 'test_rejected': existing = latest
        if existing is not None:
            exact = (not dispatch_id) or existing.get('dedupe_key') == dkey
            if not exact:
                if not _adoptable_generic_dispatch_run(existing, level=level, rn=rn, stage=stage, head_sha=head_sha, issue=issue, ticket=ticket):
                    return _outcome(False, 'review_identity_conflict', 'L2', f'worker_run:{dispatch_id or existing["id"]}', existing.get('verdict'), [])
                preview = dict(existing, action=action, review_level=level, review_round=rn,
                               head_sha=head_sha or existing['head_sha'], stage=stage or existing['stage'])
                incoming = _review_binding_for_run(preview, dispatch_id=dispatch_id or existing.get('dispatch_id') or existing['id'])
                current_acc = _review_acceptance_find(conn, issue['id'] if issue else existing.get('issue_id'))
                if current_acc is not None and _review_acceptance_blocks_adopt(current_acc, incoming, existing.get('started_at') or now):
                    return _outcome(False, 'review_identity_conflict', 'L2', f'worker_run:{dispatch_id or existing["id"]}', existing.get('verdict'), [])
                if existing['verdict'] != 'running':
                    return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or existing["id"]}', existing['verdict'], [],
                                    launch_state='terminal', run_id=existing['id'], dispatch_id=existing.get('dispatch_id') or dispatch_id)
                _update(conn, 'worker_runs', {'id': existing['id']}, {'action': action, 'review_level': level, 'round_no': rn, 'review_round': rn, 'head_sha': head_sha or existing['head_sha'], 'stage': stage or existing['stage'], 'model': model or existing['model'], 'effort': effort if effort is not None else existing['effort'], 'ticket_id': ticket['id'] if ticket else existing['ticket_id'], 'issue_id': issue['id'] if issue else existing['issue_id'], 'session_scope': session_id or existing['session_scope'], 'dedupe_key': dkey, 'summary': existing.get('summary') or f'review_launch {level} R{rn} {stage or action}'})
                run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (existing['id'],))
                binding = _review_binding_for_run(run)
                _update(conn, 'worker_runs', {'id': run['id']}, {'metrics_json': _merge_wl_metrics(run.get('metrics_json'), {**extra_metrics, 'review_binding': binding})})
                _, tbl = _review_acceptance_upsert(conn, issue['id'] if issue else run.get('issue_id'), binding=binding,
                                                   status='pending', acceptance_id=acceptance_id, now=now)
                targets = ['worker_runs'] + ([tbl] if tbl else [])
                return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or existing["id"]}', run.get('verdict') or 'running', targets,
                                launch_state=('bound' if existing.get('dispatch_id') else 'reused'), run_id=existing['id'], dispatch_id=existing.get('dispatch_id') or dispatch_id)
            if existing['verdict'] != 'running':
                return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or existing["id"]}', existing['verdict'], [],
                                launch_state='terminal', run_id=existing['id'], dispatch_id=existing.get('dispatch_id') or dispatch_id)
            if existing.get('dispatch_id'):
                return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or existing["id"]}', 'running', [],
                                launch_state='bound', run_id=existing['id'], dispatch_id=existing.get('dispatch_id'))
            _update(conn, 'worker_runs', {'id': existing['id']}, {'action': action, 'review_level': level, 'round_no': rn, 'review_round': rn, 'head_sha': head_sha or existing['head_sha'], 'stage': stage or existing['stage'], 'model': model or existing['model'], 'effort': effort if effort is not None else existing['effort'], 'ticket_id': ticket['id'] if ticket else existing['ticket_id'], 'issue_id': issue['id'] if issue else existing['issue_id'], 'session_scope': session_id or existing['session_scope'], 'dispatch_id': existing.get('dispatch_id') or dispatch_id})
            run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (existing['id'],))
            binding = _review_binding_for_run(run)
            _update(conn, 'worker_runs', {'id': run['id']}, {'metrics_json': _merge_wl_metrics(run.get('metrics_json'), {**extra_metrics, 'review_binding': binding})})
            _, tbl = _review_acceptance_upsert(conn, issue['id'] if issue else run.get('issue_id'), binding=binding,
                                               status='pending', acceptance_id=acceptance_id, now=now)
            targets = ['worker_runs'] + ([tbl] if tbl else [])
            return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or existing["id"]}', 'running', targets,
                            launch_state='reused', run_id=existing['id'], dispatch_id=existing.get('dispatch_id') or dispatch_id)
        rid = _next_id(conn, 'worker_runs', 'RUN-')
        attempt_no = (max_attempt + 1) if hist else 1
        new_dkey = dkey if attempt_no == 1 else f'{dkey}:A{attempt_no}'
        _insert(conn, 'worker_runs', {'id': rid, 'ticket_id': ticket['id'] if ticket else None, 'issue_id': issue['id'] if issue else None, 'dispatch_id': dispatch_id, 'bot_name': bot_name, 'action': action, 'review_level': level, 'model': model or '', 'effort': effort, 'round_no': rn, 'review_round': rn, 'head_sha': head_sha or '', 'stage': stage or '', 'resumed_from': None, 'attempt_no': attempt_no, 'p0': None, 'p1': None, 'p2_count': None, 'blocking': None, 'session_scope': session_id, 'dedupe_key': new_dkey, 'verdict': 'running', 'summary': f'review_launch {level} R{rn} {stage or action}', 'metrics_json': None, 'started_at': now, 'finished_at': None})
        run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (rid,))
        binding = _review_binding_for_run(run)
        _update(conn, 'worker_runs', {'id': run['id']}, {'metrics_json': _merge_wl_metrics(extra_metrics, {'review_binding': binding})})
        _, tbl = _review_acceptance_upsert(conn, issue['id'] if issue else None, binding=binding,
                                           status='pending', acceptance_id=acceptance_id, now=now)
        targets = ['worker_runs'] + ([tbl] if tbl else [])
        return _outcome(True, None, 'L2', f'worker_run:{dispatch_id or rid}', 'running', targets,
                        launch_state=('bound' if dispatch_id else 'new'), run_id=rid, dispatch_id=dispatch_id)
def bind_review_dispatch(conn, run_id, dispatch_id, now=None):
    if not dispatch_id: raise WorkLedgerError('dispatch_id is required')
    now = now or now_iso()
    with tx(conn):
        run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (str(run_id),))
        if run is None: raise WorkLedgerError(f'run not found: {run_id!r}')
        cur_d = run.get('dispatch_id')
        if cur_d and str(cur_d) != str(dispatch_id):
            raise WorkLedgerError(f'review_dispatch_conflict: {cur_d} != {dispatch_id}')
        targets = []
        if not cur_d or str(cur_d) != str(dispatch_id):
            _update(conn, 'worker_runs', {'id': run['id']}, {'dispatch_id': str(dispatch_id)})
            run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run['id'],))
            targets.append('worker_runs')
        binding = _review_binding_for_run(run, dispatch_id=str(dispatch_id))
        old_binding = _review_binding_from_row(run)
        if old_binding != binding:
            _update(conn, 'worker_runs', {'id': run['id']}, {'metrics_json': _merge_wl_metrics(run.get('metrics_json'), {'review_binding': binding})})
            if 'worker_runs' not in targets: targets.append('worker_runs')
            run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run['id'],))
        aid = None; acc_action = 'no_issue'; issue_id = run.get('issue_id')
        if issue_id is not None:
            existing_acc = _review_acceptance_find(conn, issue_id)
            cur_b = _review_binding_from_row(existing_acc) if existing_acc is not None else None
            allow = True
            if existing_acc is not None and cur_b is not None:
                if _review_binding_match(cur_b, binding):
                    aid = existing_acc['id']
                    acc_action = 'preserved_terminal' if existing_acc.get('status') != 'pending' else 'unchanged'
                    allow = False
                else:
                    cur_order = _review_binding_order(cur_b, cur_b.get('bound_at') or existing_acc.get('created_at'))
                    new_order = _review_binding_order(binding, binding.get('bound_at') or now)
                    placeholder = str(cur_b.get('dispatch_id') or '') == str(run['id'])
                    if cur_order > new_order or (cur_order == new_order and not placeholder):
                        aid = existing_acc['id']
                        acc_action = 'skipped_stale'
                        allow = False
                    elif placeholder and run.get('verdict') != 'running' and existing_acc.get('status') != 'pending':
                        old_m = _review_metrics(existing_acc)
                        old_ev = old_m.get('review_event') if isinstance(old_m.get('review_event'), dict) else {}
                        verdict_m = {k: v for k, v in old_m.items() if k not in ('review_binding', 'review_event')}
                        new_m = dict(old_m)
                        new_m['review_binding'] = dict(binding)
                        new_m['review_event'] = {'kind': old_ev.get('kind') or 'verdict', 'status': existing_acc.get('status'),
                                                 'dispatch_id': binding.get('dispatch_id'), 'stage': binding.get('stage'),
                                                 'head_sha': binding.get('head_sha'), 'round': binding.get('round'),
                                                 'level': binding.get('level'), 'role': binding.get('role')}
                        ev = _review_evidence(binding, verdict_m, (old_ev.get('kind') or 'verdict') if existing_acc.get('status') == 'waived' else None)
                        fields = {'metrics_json': json.dumps(new_m, ensure_ascii=False, sort_keys=True),
                                  'evidence_ref': ev, 'updated_at': now}
                        if any(existing_acc.get(k) != v for k, v in fields.items() if k != 'updated_at'):
                            _update(conn, 'acceptances', {'id': existing_acc['id']}, fields)
                            targets.append('acceptances')
                        aid = existing_acc['id']
                        acc_action = 'preserved_terminal'
                        allow = False
            if allow:
                aid, tbl = _review_acceptance_upsert(conn, issue_id, binding=binding, status='pending', now=now)
                acc_action = 'updated' if tbl else 'unchanged'
                if tbl: targets.append(tbl)
        return _outcome(True, None, 'L2', f'worker_run:{dispatch_id}', run.get('verdict') or 'running', targets,
                        acceptance_action=acc_action, acceptance_id=aid)


def record_acceptance_update(conn, acceptance_id, *, source_channel='c4', **fields):
    _check_fields('acceptance', fields, ACCEPTANCE_UPD)
    with tx(conn):
        cur = _one(conn, 'SELECT * FROM acceptances WHERE id=?', (str(acceptance_id),))
        if cur is None: return _outcome(False, 'fk_violation:acceptance_not_found', 'L1', f'acceptance:{acceptance_id}', None, [])
        merged = {k: fields.get(k, cur[k]) for k in ('issue_id', 'milestone_id', 'kind', 'status', 'required', 'mr_repo', 'mr_iid')}
        try:
            req = _validate_acceptance(merged['kind'], merged['status'], merged['issue_id'], merged['milestone_id'], merged['required'], merged['mr_repo'], merged['mr_iid'])
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L1', f'acceptance:{acceptance_id}', None, [])
        changes = dict(fields); now = now_iso()
        if 'required' in changes: changes['required'] = req
        if changes.get('mr_iid') is not None: changes['mr_iid'] = _int_pos('mr_iid', changes['mr_iid'])
        if changes.get('status') == 'passed' and 'verified_at' not in changes: changes['verified_at'] = now
        _update(conn, 'acceptances', {'id': str(acceptance_id)}, dict(changes, updated_at=now))
        row = _one(conn, 'SELECT * FROM acceptances WHERE id=?', (str(acceptance_id),))
        return _outcome(True, None, 'L1', f'acceptance:{row["id"]}', row['status'], ['acceptances'])
def record_mr_link(conn, *, issue_id, repo, iid, relation='deliverable', anchor_level='L2', evidence='', source_channel='c3'):
    try:
        _enum('mr relation', relation, MR_RELATIONS); _enum('anchor_level', anchor_level, _fs('L1', 'L2', 'L3', 'misc')); iid = _int_pos('mr iid', iid)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'mr:{repo}#{iid}' if repo else None, None, [])
    ent = f'mr:{repo}#{iid}'
    with tx(conn):
        issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (str(issue_id),))
        if issue is None:
            return _outcome(False, 'fk_violation:issue_not_found', 'L2', ent, None, [])
        now = now_iso(); targets = ['issue_mrs']
        mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
        if mr is None:
            _insert(conn, 'mrs', {'repo': repo, 'iid': iid, 'head_sha': '', 'state': 'open', 'draft': 0, 'author': '', 'author_role': 'owner', 'title': '', 'merge_status': '', 'approval': '', 'ci_summary': '', 'unresolved_threads': 0, 'updated_at': now, 'last_synced_at': now, 'source_branch': '', 'target_branch': '', 'reviewers': '', 'merged_at': None, 'files_changed': 0, 'prod_added': 0, 'prod_deleted': 0, 'test_added': 0, 'test_deleted': 0})
            mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid)); targets.append('mrs')
        _link_mr_issue(conn, issue['id'], repo, iid, relation, anchor_level, evidence)
        return _outcome(True, None, anchor_level, ent, mr['state'], targets)
def record_mr_sync(conn, *, repo, iid, state=None, head_sha=None, title=None, author=None, author_role=None, source_branch=None, target_branch=None, merged_at=None, linked_item_ids=None, ci_summary=None, merge_status=None, approval=None, draft=None, updated_at=None, last_synced_at=None, reviewers=None, files_changed=None, prod_added=None, prod_deleted=None, test_added=None, test_deleted=None, unresolved_threads=None, acceptance_id=None, event_id=None, source_channel='c3', ts=None):
    if not isinstance(repo, str) or not repo.strip(): return _outcome(False, 'invalid_mr_repo', 'L2', None, None, [])
    try:
        iid = _int_pos('mr iid', iid)
        if state is not None: _enum('mr state', state, MR_STATES)
        if author_role is not None: _enum('author_role', author_role, AUTHOR_ROLES)
        for k, v in (('unresolved_threads', unresolved_threads), ('files_changed', files_changed), ('prod_added', prod_added), ('prod_deleted', prod_deleted), ('test_added', test_added), ('test_deleted', test_deleted)):
            if v is not None: _int_pos(k, v, 0)
        if draft is not None: draft = _bool01('mr draft', draft)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'mr:{repo}#{iid}' if isinstance(iid, int) else None, None, [])
    ent = f'mr:{repo}#{iid}'; now = ts or now_iso()
    title_h = _parse_anchor_text(title or '')
    anchors = title_h.get('anchors') or {}
    with tx(conn):
        l1 = _l1_anchor(conn, title or '')
        bad, ekey = _l1_strict_rejection(l1)
        if bad:
            return _outcome(False, bad, 'L1', ekey or l1.get('entity_key') or ent, None, [])
        l1_issue = l1.get('issue'); l1_ticket = l1.get('ticket'); l1_evidence = ''
        if l1_issue is not None:
            l1_evidence = f'L1:title:{title}' if anchors.get('issue_ids') else (f'L1:ticket:{l1_ticket["id"]}' if l1_ticket is not None else f'L1:title:{title}')
        existing = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
        new_state = state or (existing['state'] if existing else 'open')
        new_head = head_sha if head_sha is not None else (existing['head_sha'] if existing else '')
        if existing is not None and new_state == existing['state'] and head_sha is not None and head_sha == existing['head_sha'] and (title is None or title == existing['title']) and (author is None or author == existing['author']) and (author_role is None or author_role == existing['author_role']) and (source_branch is None or source_branch == existing['source_branch']) and (target_branch is None or target_branch == existing['target_branch']) and linked_item_ids is None and not any(v is not None for v in (merged_at, ci_summary, merge_status, approval, draft, reviewers, files_changed, prod_added, prod_deleted, test_added, test_deleted, unresolved_threads)):
            return _outcome(False, 'duplicate_noop_same_state', 'L2', ent, None, [])
        if author_role is None:
            if existing is not None and author is None: author_role = existing['author_role']
            elif author is not None: author_role = 'owner' if author in ('owner', resolve_owner_author()) else 'collaborator'
            else: author_role = 'owner'
        fields = {'state': new_state, 'head_sha': new_head, 'author_role': author_role, 'updated_at': updated_at or now, 'last_synced_at': last_synced_at or now}
        for k, v in (('title', title), ('author', author), ('source_branch', source_branch), ('target_branch', target_branch), ('merged_at', merged_at), ('ci_summary', ci_summary), ('merge_status', merge_status), ('approval', approval), ('draft', draft), ('reviewers', reviewers), ('files_changed', files_changed), ('prod_added', prod_added), ('prod_deleted', prod_deleted), ('test_added', test_added), ('test_deleted', test_deleted), ('unresolved_threads', unresolved_threads)):
            if v is not None: fields[k] = v
        if existing is None:
            row = {k: (None if k == 'merged_at' else '') for k in MR_FIELDS}
            row.update(state='open', draft=0, author_role='owner', unresolved_threads=0, files_changed=0, prod_added=0, prod_deleted=0, test_added=0, test_deleted=0)
            row.update(fields, repo=repo, iid=iid); _insert(conn, 'mrs', row)
        else:
            _update(conn, 'mrs', {'repo': repo, 'iid': iid}, fields)
        mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
        targets = ['mrs']; anchor_level = 'L2'; outcome_entity = ent; outcome_status = mr['state']; misc_issue = None
        existing_links = _mr_issue_ids(conn, repo, iid)
        misc_links = [x for x in existing_links if _issue_is_misc(conn, x)]
        formal_links = [x for x in existing_links if x not in misc_links]
        if l1_issue is not None:
            _link_mr_issue(conn, l1_issue['id'], repo, iid, 'deliverable', 'L1', l1_evidence)
            targets.append('issue_mrs'); anchor_level = 'L1'
            if misc_links: _rehome_misc_links(conn, misc_links, l1_issue['id'], 'L1', l1_evidence, targets)
        else:
            resolved = [(raw, _resolve_issue_by_item(conn, raw)) for raw in (linked_item_ids or [])]
            resolved = [(raw, issue) for raw, issue in resolved if issue is not None]
            if resolved:
                for raw, issue in resolved:
                    ev2 = f'L2:item_id:{raw}'
                    _link_mr_issue(conn, issue['id'], repo, iid, 'deliverable', 'L2', ev2)
                    if 'issue_mrs' not in targets: targets.append('issue_mrs')
                    if misc_links and not _issue_is_misc(conn, issue['id']):
                        misc_links = _rehome_misc_links(conn, misc_links, issue['id'], 'L2', ev2, targets)
            elif not formal_links:
                l3 = _l3_issue_candidates(conn, repo, source_branch or (existing['source_branch'] if existing else ''), new_head)
                if len(l3) == 1:
                    issue = _one(conn, 'SELECT * FROM issues WHERE id=?', (l3[0],))
                    ev3 = f'L3:{repo}:{source_branch or new_head}'
                    _link_mr_issue(conn, issue['id'], repo, iid, 'deliverable', 'L3', ev3)
                    targets.append('issue_mrs'); anchor_level = 'L3'
                    if misc_links: _rehome_misc_links(conn, misc_links, issue['id'], 'L3', ev3, targets)
                elif not existing_links:
                    misc_key = f'misc:mr:{repo}#{iid}'
                    misc_issue = _misc_issue(conn, misc_key, title=f'[misc] {repo}#{iid} {title or ""}'.strip())
                    _link_mr_issue(conn, misc_issue['id'], repo, iid, 'deliverable', 'misc', f'misc:l3_candidates={l3}')
                    targets.extend(['issues', 'issue_mrs']); anchor_level = 'misc'; outcome_entity = misc_issue['id']; outcome_status = misc_issue['status']
                else:
                    anchor_level = 'misc'; outcome_entity = misc_links[0]
                    mi = _one(conn, 'SELECT * FROM issues WHERE id=?', (str(misc_links[0]),))
                    outcome_status = mi['status']
            elif misc_links:
                _rehome_misc_links(conn, misc_links, formal_links[0], 'L2', f'L2:dedupe_formal_link:{formal_links[0]}', targets)
        linked_issues = _mr_issue_ids(conn, repo, iid)
        if new_state == 'merged':
            for issue_id in linked_issues:
                acc = _find_mr_merge_acceptance(conn, issue_id, repo, iid)
                if acc is not None:
                    status = acc['status']
                    if status == 'pending': status = 'in_progress'
                    _update(conn, 'acceptances', {'id': acc['id']}, {'status': status, 'evidence_ref': f'mr:{repo}#{iid}@head={new_head} state=merged', 'metrics_json': json.dumps({'repo': repo, 'iid': iid, 'head_sha': new_head, 'state': 'merged'}, ensure_ascii=False, sort_keys=True), 'updated_at': now})
                    if 'acceptances' not in targets: targets.append('acceptances')
                else:
                    aid = acceptance_id or _next_id(conn, 'acceptances', 'ACC-')
                    _insert(conn, 'acceptances', {'id': aid, 'issue_id': issue_id, 'milestone_id': None, 'kind': 'mr_merge', 'title': f'[issue:{issue_id}] MR {repo}#{iid} 合入', 'criteria': 'MR merged', 'status': 'pending', 'required': 1, 'mr_repo': repo, 'mr_iid': iid, 'baseline_a': None, 'measured_b': None, 'metrics_json': json.dumps({'repo': repo, 'iid': iid, 'head_sha': new_head, 'state': 'merged'}, ensure_ascii=False, sort_keys=True), 'evidence_ref': f'mr:{repo}#{iid}@head={new_head} state=merged', 'due_at': None, 'created_at': now, 'updated_at': now, 'verified_at': None})
                    if 'acceptances' not in targets: targets.append('acceptances')
        elif new_state == 'open' and head_sha is not None and existing is not None and existing.get('head_sha') != head_sha:
            for issue_id in linked_issues:
                acc = _find_mr_merge_acceptance(conn, issue_id, repo, iid)
                if acc is not None and acc['status'] not in ('passed', 'waived'):
                    _update(conn, 'acceptances', {'id': acc['id']}, {'evidence_ref': f'mr:{repo}#{iid}@head={new_head} state=open', 'metrics_json': json.dumps({'repo': repo, 'iid': iid, 'head_sha': new_head, 'state': 'open'}, ensure_ascii=False, sort_keys=True), 'updated_at': now})
                    if 'acceptances' not in targets: targets.append('acceptances')
        return _outcome(True, None, anchor_level, outcome_entity, outcome_status, targets)
def _route_issue_for_mr(conn, repo, iid, workstream, project_id, now):
    proj_id = project_id or default_project_for_repo(conn, repo, workstream)
    pat = re.compile(rf'(?<![A-Za-z0-9_./-]){re.escape(repo)}#{int(iid)}(?![0-9])')
    refs = (f'{repo}#{int(iid)}', f'{repo}!{int(iid)}')
    rows = _all(conn, "SELECT * FROM issues WHERE project_id=? AND status IN ('open', 'active') ORDER BY id", (proj_id,))
    issue = next((r for r in rows if r.get('remote_issue_ref') in refs or pat.search(r.get('title') or '')), None)
    if issue is not None: return issue, False
    iid_new = _next_id(conn, 'issues', 'ISS-')
    _insert(conn, 'issues', {'id': iid_new, 'project_id': proj_id, 'milestone_id': None, 'title': f'Collaborator MR {repo}#{iid}', 'summary': '', 'status': 'open', 'remote_issue_ref': None, 'owner_card_item_id': None, 'rehome_candidate': 0, 'rehome_status': None, 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
    return _one(conn, 'SELECT * FROM issues WHERE id=?', (iid_new,)), True
def record_mr_route(conn, *, repo, iid, workstream=None, author_role=None, project_id=None, evidence='', source_channel='c3'):
    try:
        iid = _int_pos('mr iid', iid)
        if author_role is not None: _enum('author_role', author_role, AUTHOR_ROLES)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L3', f'mr:{repo}#{iid}' if isinstance(iid, int) else None, None, [])
    ent = f'mr:{repo}#{iid}'
    with tx(conn):
        mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
        if mr is None: return _outcome(False, 'fk_violation:mr_not_found', 'L3', ent, None, [])
        now = now_iso(); targets = []
        if author_role is not None and author_role != mr['author_role']:
            conn.execute('UPDATE mrs SET author_role=?, updated_at=? WHERE repo=? AND iid=?', (author_role, now, repo, iid)); targets.append('mrs')
        links = _all(conn, 'SELECT * FROM issue_mrs WHERE mr_repo=? AND mr_iid=? ORDER BY issue_id', (repo, iid))
        ev = evidence or f'route:workstream={workstream or ""};author_role={author_role or mr["author_role"]}'
        link_ids = [x['issue_id'] for x in links]
        misc_ids = [x for x in link_ids if _issue_is_misc(conn, x)]
        formal_ids = [x for x in link_ids if x not in misc_ids]
        if links and not misc_ids:
            for link in links:
                conn.execute("UPDATE issue_mrs SET anchor_level='L3', evidence=? WHERE issue_id=? AND mr_repo=? AND mr_iid=?", (ev, link['issue_id'], repo, iid))
            targets.append('issue_mrs')
        else:
            issue, created = _route_issue_for_mr(conn, repo, iid, workstream, project_id, now)
            if created: targets.append('issues')
            if misc_ids and _issue_is_misc(conn, issue['id']):
                for mid in misc_ids:
                    conn.execute("UPDATE issue_mrs SET anchor_level='L3', evidence=? WHERE issue_id=? AND mr_repo=? AND mr_iid=?", (ev, mid, repo, iid))
                targets.append('issue_mrs')
            else:
                _link_mr_issue(conn, issue['id'], repo, iid, 'deliverable', 'L3', ev); targets.append('issue_mrs')
                if misc_ids: _rehome_misc_links(conn, misc_ids, issue['id'], 'L3', ev, targets)
                if formal_ids:
                    for fid in formal_ids:
                        conn.execute("UPDATE issue_mrs SET anchor_level='L3', evidence=? WHERE issue_id=? AND mr_repo=? AND mr_iid=?", (ev, fid, repo, iid))
                    if 'issue_mrs' not in targets: targets.append('issue_mrs')
        return _outcome(True, None, 'L3', ent, mr['state'], targets)
def record_ci_sync(conn, *, repo, iid, ci_summary=None, status=None, error_code=None, linked_item=None, blocking=None, source_channel='c3', ts=None):
    try: iid = _int_pos('mr iid', iid)
    except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
    ent = f'mr:{repo}#{iid}'; now = ts or now_iso()
    summary = ci_summary
    if summary is None:
        if error_code in ('ci_failed', 'failed', 'red') or status in ('failed', 'red', 'error') or blocking is True: summary = 'red'
        elif status in ('green', 'passed', 'success') or error_code in ('ci_green', 'green'): summary = 'green'
        else: summary = status or error_code or ''
    with tx(conn):
        mr = _one(conn, 'SELECT * FROM mrs WHERE repo=? AND iid=?', (repo, iid))
        if mr is None: return _outcome(False, 'fk_violation:mr_not_found', 'L2', ent, None, [])
        conn.execute('UPDATE mrs SET ci_summary=?, updated_at=?, last_synced_at=? WHERE repo=? AND iid=?', (summary, now, now, repo, iid))
        targets = ['mrs']
        linked_issues = set(_mr_issue_ids(conn, repo, iid))
        accs = {}
        if linked_issues:
            ph = ','.join('?' * len(linked_issues))
            acc_rows = _all(conn, f"SELECT * FROM acceptances WHERE kind='mr_merge' OR (kind='deliverable' AND issue_id IN ({ph}))", tuple(sorted(linked_issues)))
        else:
            acc_rows = _all(conn, "SELECT * FROM acceptances WHERE kind='mr_merge'")
        for row in acc_rows:
            if row.get('mr_repo') is None and row.get('mr_iid') is None:
                if row.get('issue_id') not in linked_issues: continue
                if (repo, int(iid)) not in _mr_refs_in_text(conn, row.get('title') or ''): continue
            elif not (row['kind'] == 'mr_merge' and row.get('mr_repo') == repo and int(row.get('mr_iid') or 0) == int(iid)): continue
            accs[row['id']] = row
        for aid, acc in accs.items():
            try:
                metrics = json.loads(acc.get('metrics_json') or '{}')
                if not isinstance(metrics, dict): metrics = {}
            except Exception:
                metrics = {}
            metrics.update({'repo': repo, 'iid': iid, 'head_sha': mr['head_sha'] or '', 'state': mr['state'], 'ci_summary': summary, 'ci_status': status or error_code or summary})
            if blocking is not None: metrics['blocking'] = bool(blocking)
            old_ref = str(acc.get('evidence_ref') or '').strip()
            ev = f'ci:{repo}#{iid}:{summary}'
            new_ref = f'{old_ref};ci={summary}' if old_ref and f'ci={summary}' not in old_ref else (old_ref or ev)
            conn.execute('UPDATE acceptances SET metrics_json=?, evidence_ref=?, updated_at=? WHERE id=?', (json.dumps(metrics, ensure_ascii=False, sort_keys=True), new_ref, now, aid))
            if 'acceptances' not in targets: targets.append('acceptances')
        return _outcome(True, None, 'L2', ent, mr['state'], targets)
def record_bot_item_status(conn, *, item_id, to_status, from_status=None, note=None, chat_id=None, session_id=None, event_id=None, reopen=False, reason=None, audit_log=None, source_channel='c2', ts=None):
    try: n = int(item_id)
    except (TypeError, ValueError): return _outcome(False, 'invalid_item_id', 'L2', None, None, [])
    now = ts or now_iso()
    with tx(conn):
        issue = _resolve_issue_by_item(conn, n)
        if issue is None: return _outcome(False, 'fk_violation:issue_not_found', 'L2', None, None, [])
        ticket = _ticket_for_issue(conn, issue['id'])
        ent = f'ticket:{ticket["id"]}' if ticket else f'issue:{issue["id"]}'
        src = from_status if from_status is not None else (ticket['status'] if ticket else issue['status'])
        if to_status == 'done':
            if issue['status'] in ('done', 'canceled'):
                conn.execute('UPDATE issues SET updated_at=? WHERE id=?', (now, issue['id']))
                return _outcome(True, None, 'L2', f'issue:{issue["id"]}', issue['status'], ['issues'])
            targets = ['issues']; changed_ticket = False
            for t in _all(conn, "SELECT * FROM tickets WHERE issue_id=? AND status != 'closed'", (issue['id'],)):
                conn.execute("UPDATE tickets SET status='closed', wait_kind=NULL, wait_until=NULL, wait_reason=NULL, closed_at=COALESCE(closed_at, ?), latest_note=?, updated_at=? WHERE id=?", (now, note or t['latest_note'] or '', now, t['id']))
                changed_ticket = True
            new_status = 'active' if issue['status'] == 'open' else issue['status']
            conn.execute('UPDATE issues SET status=?, updated_at=? WHERE id=?', (new_status, now, issue['id']))
            if changed_ticket: targets.append('tickets')
            return _outcome(True, None, 'L2', f'issue:{issue["id"]}', new_status, targets)
        if to_status == 'canceled':
            targets = ['issues', 'tickets']
            conn.execute("UPDATE tickets SET status='closed', wait_kind=NULL, wait_until=NULL, wait_reason=NULL, closed_at=COALESCE(closed_at, ?), updated_at=? WHERE issue_id=? AND status != 'closed'", (now, now, issue['id']))
            conn.execute("UPDATE issues SET status='canceled', closed_at=COALESCE(closed_at, ?), updated_at=? WHERE id=?", (now, now, issue['id']))
            return _outcome(True, None, 'L2', f'issue:{issue["id"]}', 'canceled', targets)
        map_status = {'planned': 'working', 'working': 'working', 'waiting': 'waiting', 'needs_you': 'needs_you'}.get(to_status, 'working')
        err = _guard_outcome(issue, map_status, 'L2')
        if err: return err
        if src in ('done', 'closed', 'canceled') and to_status != src and to_status in ACTIVE_TRANSITION_TARGETS:
            clean = str(reason or '').strip()
            allowed = src != 'canceled' and bool(reopen) and bool(clean) and to_status in ('working', 'active')
            if not allowed: return _outcome(False, f'illegal_state_transition:{src}->{to_status}', 'L2', ent, None, [])
        if ticket is None:
            try: ticket, _ = _ensure_ticket_for_issue(conn, issue, bot_name='Planner', to_bot='Lead', now=now, orca_item_id=n, chat_id=chat_id)
            except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', ent, None, [])
        note_val = _UNSET if note is None else note
        try:
            row = _transition_ticket(conn, ticket, map_status, reopen=reopen, reason=reason, audit_log=audit_log, now=now, latest_note=note_val, wait_default='in_flight')
        except WorkLedgerError as exc:
            return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
def derive_session_scope(chat_type=None, chat_id=None, thread_id=None, sender_role=None, scope=None):
    if scope == 'group_thread' or (chat_type == 'group' and thread_id): return f'group:{chat_id}:thread:{thread_id}'
    if scope == 'owner_dm' or sender_role == 'owner' or chat_type == 'p2p': return 'owner_dm'
    if scope == 'guest_dm': return 'guest_dm'
    if chat_type == 'group': return f'group:{chat_id}'
    return scope or 'guest_dm'
def _bridge_ticket(conn, *, ticket_id=None, session_scope=None, chat_id=None, request_id=None, item_id=None, issue_id=None, now=None):
    now = now or now_iso()
    if ticket_id is not None:
        t = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),))
        if t is not None: return t
    if session_scope or request_id:
        if session_scope:
            t = _one(conn, 'SELECT * FROM tickets WHERE session_scope=? ORDER BY updated_at DESC, id DESC LIMIT 1', (session_scope,))
            if t is not None: return t
        if request_id:
            t = _one(conn, 'SELECT * FROM tickets WHERE request_id=? ORDER BY updated_at DESC, id DESC LIMIT 1', (request_id,))
            if t is not None and (not session_scope or not t.get('session_scope') or str(t.get('session_scope')) == str(session_scope)): return t
        anchor = _resolve_anchor(conn, item_id=item_id, issue_id=issue_id, chat_id=None, allow_misc=False)
        issue = anchor.get('issue')
        if issue is None:
            key = f'misc:bridge:{session_scope or request_id}'
            issue = _misc_issue(conn, key, title=f'[misc] bridge {session_scope or request_id}')
        t, _ = _ensure_ticket_for_issue(conn, issue, bot_name='惊舟', to_bot='Planner', now=now, session_scope=session_scope, request_id=request_id, chat_id=chat_id, reuse=False)
        return t
    for col, val in (('session_scope', session_scope), ('request_id', request_id), ('orca_chat_id', chat_id)):
        if val:
            t = _one(conn, f'SELECT * FROM tickets WHERE {col}=? ORDER BY updated_at DESC, id DESC LIMIT 1', (val,))
            if t is not None: return t
    anchor = _resolve_anchor(conn, item_id=item_id, issue_id=issue_id, chat_id=chat_id, allow_misc=False)
    issue = anchor.get('issue')
    if issue is None: return None
    t = _ticket_for_issue(conn, issue['id'])
    if t is not None: return t
    t, _ = _ensure_ticket_for_issue(conn, issue, bot_name='惊舟', to_bot='Planner', now=now, session_scope=session_scope, request_id=request_id, chat_id=chat_id)
    return t
def record_bridge_route(conn, *, chat_type='p2p', chat_id=None, thread_id=None, sender_role='owner', text='', target_bot=None, request_id=None, ticket_id=None, item_id=None, issue_id=None, session_scope=None, scope=None, source_channel='c2'):
    scope = scope or session_scope or derive_session_scope(chat_type, chat_id, thread_id, sender_role)
    now = now_iso()
    with tx(conn):
        try: ticket = _bridge_ticket(conn, ticket_id=ticket_id, session_scope=scope, chat_id=chat_id, request_id=request_id, item_id=item_id, issue_id=issue_id, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
        if ticket is None: return _outcome(False, 'anchor_conflict:no_ticket_target', 'L2', None, None, [])
        eff_target = target_bot
        if sender_role != 'owner' and target_bot not in ('惊舟', 'Planner'):
            eff_target = 'Planner'
        extra = {'session_scope': scope, 'orca_chat_id': chat_id or ticket.get('orca_chat_id'), 'latest_note': (text or '')[:500]}
        if eff_target: extra['to_bot'] = eff_target
        target = 'working' if (sender_role != 'owner' and ticket['status'] != 'closed') else ticket['status']
        issue = _issue_for_ticket(conn, ticket)
        err = _guard_outcome(issue, 'working' if target == 'closed' else target, 'L2')
        if err: return err
        try: row = _transition_ticket(conn, ticket, target, extra=extra, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
def _escalate_target_from_text(text):
    parsed = protocols.parse_escalate(text or '')
    return parsed.get('target') if parsed else None
def record_bridge_escalation_marker(conn, *, text='', chat_id=None, thread_id=None, chat_type='group', sender_role='guest', target_bot=None, ticket_id=None, item_id=None, issue_id=None, request_id=None, session_scope=None, status='handed_off', source_channel='c2'):
    target = _escalate_target_from_text(text) or target_bot
    if target not in ESCALATE_TARGETS:
        return _outcome(False, 'invalid_escalate_target', 'L2', f'ticket:{ticket_id}' if ticket_id else None, None, [])
    scope = session_scope or derive_session_scope(chat_type, chat_id, thread_id, sender_role)
    now = now_iso()
    with tx(conn):
        try: ticket = _bridge_ticket(conn, ticket_id=ticket_id, session_scope=scope, chat_id=chat_id, request_id=request_id, item_id=item_id, issue_id=issue_id, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
        if ticket is None: return _outcome(False, 'anchor_conflict:no_ticket_target', 'L2', None, None, [])
        extra = {'session_scope': scope, 'orca_chat_id': chat_id or ticket.get('orca_chat_id'), 'to_bot': target, 'latest_note': (text or '')[:500]}
        try: row = _transition_ticket(conn, ticket, status, extra=extra, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        targets = ['tickets']; lvl = 'L1' if status == 'handed_off' else 'L2'
        if lvl == 'L1':
            conn.execute('UPDATE issues SET updated_at=? WHERE id=?', (now, ticket['issue_id'])); targets.append('issues')
        return _outcome(True, None, lvl, f'ticket:{row["id"]}', row['status'], targets)
def record_bridge_escalation_route(conn, *, request_id, target_bot=None, escalated_from=None, ticket_id=None, session_scope=None, chat_id=None, text='', issue_id=None, item_id=None, source_channel='c2'):
    if target_bot not in BOT_ROUTE_TARGETS and target_bot not in ESCALATE_TARGETS:
        return _outcome(False, 'target_not_allowed', 'L2', f'ticket:{ticket_id}' if ticket_id else None, None, [])
    if escalated_from and escalated_from not in ('owner',) and target_bot not in ('惊舟', 'Planner'):
        return _outcome(False, 'target_not_allowed', 'L2', f'ticket:{ticket_id}' if ticket_id else None, None, [])
    now = now_iso(); dkey = f'bridge:{request_id}:escalate'
    with tx(conn):
        try: ticket = _bridge_ticket(conn, ticket_id=ticket_id, session_scope=session_scope, chat_id=chat_id, request_id=request_id, item_id=item_id, issue_id=issue_id, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
        if ticket is None: return _outcome(False, 'anchor_conflict:no_ticket_target', 'L2', None, None, [])
        if _dedupe_get(conn, dkey):
            return _outcome(False, 'already_escalated', 'L2', f'ticket:{ticket["id"]}', None, [])
        extra = {'to_bot': target_bot, 'latest_note': (text or f'escalated_from={escalated_from or ""}')[:500]}
        if session_scope: extra['session_scope'] = session_scope
        if chat_id: extra['orca_chat_id'] = chat_id
        try: row = _transition_ticket(conn, ticket, 'handed_off', extra=extra, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        _dedupe_put(conn, dkey, source_channel, f'ticket:{ticket["id"]}', now)
        return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
def record_bridge_disposition(conn, *, body='', ticket_id=None, item_id=None, issue_id=None, chat_id=None, request_id=None, session_scope=None, source_channel='c2'):
    now = now_iso()
    parsed = protocols.parse_bridge_state(body or '')
    with tx(conn):
        try: ticket = _bridge_ticket(conn, ticket_id=ticket_id, session_scope=session_scope, chat_id=chat_id, request_id=request_id, item_id=item_id, issue_id=issue_id, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L1', None, None, [])
        if ticket is None:
            return _outcome(False, 'invalid_disposition_tag', 'L1', None, None, [])
        ent = f'ticket:{ticket["id"]}'
        if parsed is None:
            return _outcome(False, 'invalid_disposition_tag', 'L1', ent, None, [])
        map_status = {'item_synced': 'working', 'needs_owner': 'needs_you', 'qa_closed': 'closed'}[parsed['state']]
        try: row = _transition_ticket(conn, ticket, map_status, extra={'latest_note': (body or '')[:500]}, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L1', ent, None, [])
        return _outcome(True, None, 'L1', ent, row['status'], ['tickets'])
def check_bridge_delivery(body='', ticket_id=None):
    text = body or ''
    blocked = bool(re.search(r'\[\[\s*ESCALATE\s*:|\[\s*escalate\s*:', text, re.IGNORECASE))
    if blocked:
        return _outcome(False, 'escalate_marker_not_delivered', 'none', f'ticket:{ticket_id}' if ticket_id else None, None, [])
    return _outcome(True, None, 'none', f'ticket:{ticket_id}' if ticket_id else None, None, [])
def record_rollover_reply(conn, *, reply_to_id, body='', ticket_id=None, chat_id=None, session_id=None, source_channel='c2'):
    now = now_iso()
    with tx(conn):
        ticket = _one(conn, 'SELECT * FROM tickets WHERE handoff_msg_id=?', (reply_to_id,)) if reply_to_id else None
        if ticket is None and ticket_id is not None: ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),))
        if ticket is None: return _outcome(False, 'fk_violation:ticket_not_found', 'L2', f'ticket:{ticket_id}' if ticket_id else None, None, [])
        extra = {'latest_note': (body or '')[:500]}
        if chat_id: extra['orca_chat_id'] = chat_id
        if session_id: extra['session_scope'] = session_id
        try: row = _transition_ticket(conn, ticket, 'working', extra=extra, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
def record_sidechat_handover(conn, *, reason, item_id=None, ticket_id=None, question_message_id=None, chat_id=None, session_id=None, source_channel='c2'):
    if reason not in ('replaced', 'deleted', 'closed'):
        return _outcome(False, f'invalid_sidechat_reason:{reason}', 'L2', f'ticket:{ticket_id}' if ticket_id else None, None, [])
    now = now_iso()
    with tx(conn):
        ticket = _one(conn, 'SELECT * FROM tickets WHERE id=?', (str(ticket_id),)) if ticket_id is not None else None
        if ticket is None:
            anchor = _resolve_anchor(conn, item_id=item_id, allow_misc=False)
            issue = anchor.get('issue'); ticket = anchor.get('ticket')
            if ticket is None and issue is not None:
                try: ticket, _ = _ensure_ticket_for_issue(conn, issue, bot_name='Utility', to_bot='Utility', now=now)
                except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', None, None, [])
        if ticket is None: return _outcome(False, 'anchor_conflict:no_ticket_target', 'L2', None, None, [])
        if reason == 'replaced':
            extra = {'latest_note': f'sideChatHandover:replaced {question_message_id or ""}'.strip()}
            if chat_id: extra['orca_chat_id'] = chat_id
            if session_id: extra['session_scope'] = session_id
            try: row = _transition_ticket(conn, ticket, 'working', extra=extra, now=now)
            except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
            return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
        try: row = _transition_ticket(conn, ticket, 'closed', extra={'latest_note': f'sideChatHandover:{reason}'}, now=now)
        except WorkLedgerError as exc: return _outcome(False, str(exc), 'L2', f'ticket:{ticket["id"]}', None, [])
        return _outcome(True, None, 'L2', f'ticket:{row["id"]}', row['status'], ['tickets'])
def record_hook_event(conn, *, event_id, tool_name='Bash', command='', dispatch_id=None, entity_key=None, tool_input=None, session_id=None, source_channel='hook'):
    key = f'hook:event:{event_id}'
    ent = f'worker_run:{dispatch_id}' if dispatch_id else entity_key
    with tx(conn):
        if _dedupe_get(conn, key):
            return _outcome(False, 'duplicate_hook_event_id', 'L2', ent, None, [])
        _dedupe_put(conn, key, source_channel, ent or key, now_iso())
        return _outcome(False, 'pre_tool_use_no_business_write', 'L2', ent, None, [])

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
ITEM_ROLE_RE = re.compile(r'(?<![A-Za-z0-9_])(Planner|Lead|Utility|Utility)\s*Item\s*#?(\d+)(?!\d)')
def _stat_source(path):
    st = os.stat(path); return {'path': path, 'mtime_ns': st.st_mtime_ns, 'size': st.st_size}
def _ro_uri_path(path):
    p = _abs(path)
    if all(('A' <= c <= 'Z') or ('a' <= c <= 'z') or ('0' <= c <= '9') or c in '/._-~' for c in p): return p
    from urllib.parse import quote
    return quote(p, safe='/')
def _sqlite_ro(path, label):
    if not os.path.isfile(path): raise WorkLedgerError(f'{label} not found: {path}')
    try: conn = sqlite3.connect('file:' + _ro_uri_path(path) + '?mode=ro', uri=True, timeout=5, factory=_WLConn)
    except sqlite3.Error as exc: raise WorkLedgerError(f'{label} cannot open read-only: {exc}')
    conn.row_factory = sqlite3.Row; conn.execute('PRAGMA query_only=ON'); return conn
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
    import datetime
    if not isinstance(text, str) or not text.strip(): return None
    raw = text.strip()
    try: dt = datetime.datetime.fromisoformat(raw[:-1] + '+00:00' if raw.endswith('Z') else raw)
    except ValueError: return None
    return dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt.astimezone(datetime.timezone.utc)
def _safe_output_path(path, label, sources, json_out=None, bots_dir=None):
    from common.fsutil import path_within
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
def _item_mapping(meta, repos):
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
        meta = meta_by_num.get(n, {}); mapped = _item_mapping(meta, item_repos.get(n, []))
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
            target = int(m.group(2) if kind == 'role' else m.group(1)); role = protocols.normalize_bot_name(m.group(1)) if kind == 'role' else None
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
    import glob
    keys = ('mr_ledger_db', 'bot_items_db', 'improvement_json'); labels = {'mr_ledger_db': 'mr-ledger-db', 'bot_items_db': 'bot-items-db', 'improvement_json': 'improvement-json'}
    for k in keys:
        if not os.path.isfile(paths[k]): raise WorkLedgerError(f'{labels[k]} not found: {paths[k]}')
    before = {k: _stat_source(paths[k]) for k in keys}
    bi = _sqlite_ro(paths['bot_items_db'], 'bot-items-db')
    try:
        bi.execute('BEGIN')
        item_rows = _load_table(bi, 'items', ('number', 'uid', 'owner_bot_id', 'status', 'title', 'description', 'done_means'), 'bot-items-db', 'number')
        bi.execute('COMMIT')
    finally: bi.close()
    all_items = {}
    for row in item_rows:
        if row['status'] not in ACTIVE_ITEM_STATUSES and row['status'] not in CLOSED_ITEM_STATUSES: raise WorkLedgerError(f"bot-items-db: unsupported item status {row['status']!r} on item {row['number']}")
        all_items[row['number']] = row
    active_items = [all_items[n] for n in sorted(all_items) if all_items[n]['status'] in ACTIVE_ITEM_STATUSES]
    ml = _sqlite_ro(paths['mr_ledger_db'], 'mr-ledger-db')
    try:
        ml.execute('BEGIN')
        meta_rows = _load_table(ml, 'item_meta', ('item_id', 'bot', 'status', 'workstream', 'linked_mrs', 'track', 'track_override', 'wait_kind', 'wait_until'), 'mr-ledger-db')
        mr_rows = _load_table(ml, 'mrs', ('repo', 'iid', 'head_sha', 'state', 'draft', 'author', 'title', 'merge_status', 'approval', 'ci_summary', 'unresolved_threads', 'updated_at', 'last_synced_at', 'source_branch', 'target_branch', 'reviewers', 'merged_at', 'linked_item_ids'), 'mr-ledger-db', 'repo,iid')
        ml.execute('COMMIT')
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
    def bot_of(n): return protocols.normalize_bot_name(bot_map.get(active[n]['owner_bot_id'], f"unknown:{active[n]['owner_bot_id']}"))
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
        cand = {'candidate_id': f'CAND-{idx:03d}', 'orca_item_ids': nums, 'orca_item_ids_by_role': roles, 'other_bot_names': sorted(set(other_bots)), 'primary_item_id': primary_num, 'title': active[primary_num].get('title') or '', 'item_statuses': {str(n): active[n]['status'] for n in nums}, 'suggested_issue_status': 'active' if any(active[n]['status'] == 'working' for n in nums) else 'open', 'project_id': project, 'milestone_id': milestone, 'unmapped_reason': reason, 'mapping_conflict': conflict, 'workstreams': meta_vals('workstream'), 'tracks': meta_vals('track'), 'track_overrides': meta_vals('track_override'), 'linked_mrs': linked_union, 'wait_kinds': raw_waits, 'mapped_wait_kinds': sorted({k for w in raw_waits if (k := protocols.normalize_wait_kind(w)) is not None}), 'unmapped_wait_kinds': sorted({w for w in raw_waits if protocols.normalize_wait_kind(w) is None}), 'wait_until': wait_until, 'dedupe_keys': sorted({('shared_linked_mr:' + e['key']) if e['type'] == 'shared_linked_mr' else f"item_ref:{e['from']}->{e['to']}" for e in edges if set(e.get('items', [e.get('from'), e.get('to')])) <= nums_set})}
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
        raw_age = (generated_at - dt).total_seconds() / 86400.0; age = round(raw_age, 2); base.update(age_days=age, suggested_milestone=None)
        if raw_age > 30:
            base.update(bucket='owner_confirm_cleanup', reason='owner author, updated_at older than 30 days; Owner confirm cleanup (no active milestone)'); cleanup.append(base)
        else:
            base.update(bucket='owner_recent', reason='owner author, updated_at within 30 days; recent ownership', suggested_project=REPO_MAP.get(row['repo'], (None, None))[0]); recent.append(base)
    return {'owner_author': owner_author, 'threshold_days': 30, 'generated_at': generated_at.isoformat().replace('+00:00', 'Z'), 'open_mrs_total': len(open_rows), 'open_mrs_with_active_item': with_active, 'no_owner_open_total': len(collab) + len(cleanup) + len(recent) + len(unknown_time), 'collaboration': collab, 'owner_confirm_cleanup': cleanup, 'owner_recent': recent, 'owner_time_unparseable': unknown_time, 'counts': {'collaboration': len(collab), 'owner_confirm_cleanup': len(cleanup), 'owner_recent': len(recent), 'owner_time_unparseable': len(unknown_time)}}

def _md_cell(val):
    if val is None: return '-'
    return str(val).replace('|', '\\|').replace('\r\n', '<br>').replace('\n', '<br>').replace('\r', '<br>')
def _render_preview(result):
    ch1, ch2, ch3, ch4 = result['chapter1'], result['chapter2'], result['chapter3'], result['chapter4']
    def js(x): return json.dumps(x, ensure_ascii=False, sort_keys=True)
    lines = ['# 统一工作台账 Stage 1 只读迁移预览', '', f"- 生成时间: {result['generated_at']}", f"- Schema: work_ledger schema_version={result['schema_version']} (migrate-dry-run; 未打开/未写入目标 work_ledger DB)", f"- owner_author: `{result['owner_author']}`", '', '## 1. 汇总与零污染', '']
    old = ch1['old_sources']
    lines.append(f"- 旧源统计: bot-items items total={old['bot_items']['total']} status={js(old['bot_items']['status_counts'])}; item_meta total={old['item_meta']['total']}; mrs total={old['mrs']['total']} state={js(old['mrs']['state_counts'])}; improvement total={old['improvement']['total']} stage={js(old['improvement']['stage_counts'])}")
    lines += [f"- 合并前活跃 Item→候选 Issue: active_items={ch1['active_item_count']} → candidate_issues={ch1['candidate_issue_count']} (merged_items={ch1['merged_item_count']})", f"- project 分布: {js(ch1['project_distribution'])}", f"- milestone 分布: {js(ch1['milestone_distribution'])}", f"- 零污染 zero_pollution={str(result['zero_pollution']).lower()}", '', '| 源 | path | before mtime_ns | before size | after mtime_ns | after size | unchanged |', '|---|---|---:|---:|---:|---:|---|']
    for key in ('mr_ledger_db', 'bot_items_db', 'improvement_json'):
        s = result['sources'][key]
        lines.append('| ' + ' | '.join(_md_cell(v) for v in (key, f"`{s['path']}`", s['before']['mtime_ns'], s['before']['size'], s['after']['mtime_ns'], s['after']['size'], str(s['unchanged']).lower())) + ' |')
    lines += ['', '## 2. 去重活跃 Issues', '', '- 权威来源: bot-items items.status in planned/working/waiting/needs_you；左连接 mr_item_ledger.item_meta。', '- 显式归并协议: 共享 linked_mrs 键；标题中的角色限定 `Planner/Lead/Utility Item #NNN`（历史Utility归一为Utility）（角色必须等于目标 Item owner bot）；标题中的裸 Spec 协议 `Item NNN`。description/done_means 自由段落引用仅记录待核，不自动合并；多主题或映射冲突不强行归口。', f"- 候选 Issue 数: {ch2['candidate_issue_count']} (活跃 Item {ch2['active_item_count']} 个)", f"- project 分布: {js(ch2['project_distribution'])}", f"- milestone 分布: {js(ch2['milestone_distribution'])}", f"- 未命中映射(人工核对): {len(ch2['unmapped'])}", '']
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
    lines += ['| ' + ' | '.join(_md_cell(v) for v in (r['improvement_id'], r['stage'], r['acceptance_status'], r['item_id'], r['item_status'] or '-', r['classification'], r['title'])) + ' |' for r in ch3['acceptances']]
    lines += ['', '## 4. 无主 Open MR', '', f"- state=open MR 总数={ch4['open_mrs_total']}，其中关联活跃 Item={ch4['open_mrs_with_active_item']}；无主 Open MR={ch4['no_owner_open_total']} (linked_item_ids 为空或全部关联 Item 非活跃)", f"- 分流: 协作评审(author!=owner)={ch4['counts']['collaboration']}, Owner确认清理(owner且>30天)={ch4['counts']['owner_confirm_cleanup']}, Owner近期归口(owner且<=30天)={ch4['counts']['owner_recent']}, 时间不可解析={ch4['counts']['owner_time_unparseable']}", '']
    for title, key in (('4.1 协作评审建议（author != owner_author）', 'collaboration'), ('4.2 Owner 确认清理（owner 且 updated_at >30 天，单列不混活跃 Milestone）', 'owner_confirm_cleanup'), ('4.3 Owner 近期归口（owner 且 updated_at <=30 天）', 'owner_recent'), ('4.4 时间不可解析（人工核对）', 'owner_time_unparseable')):
        rows = ch4[key]
        lines += [f"### {title} ({len(rows)})", '', '| repo | iid | author | updated_at | age_days | linked_item_ids | suggested_milestone | title |', '|---|---:|---|---|---:|---|---|---|']
        lines += ['| ' + ' | '.join(_md_cell(v) for v in (r['repo'], r['iid'], r['author'], r['updated_at'], r.get('age_days', '-'), r['linked_item_ids'], r.get('suggested_milestone') or '-', r['title'])) + ' |' for r in rows] + ['']
    return '\n'.join(lines).rstrip() + '\n'
def _default_migration_sources(profile=None):
    root = orca_root(profile)
    return {'mr_ledger_db': os.path.join(root, 'state', 'mr_item_ledger.sqlite'), 'bot_items_db': os.path.join(root, 'bot-items.sqlite'), 'improvement_json': os.path.join(root, 'state', 'improvement_ledger.json'), 'bots_dir': os.path.join(root, 'bots')}
def _counts(values):
    out = {}
    for val in values: out[val] = out.get(val, 0) + 1
    return out
def migrate_dry_run(mr_ledger_db=None, bot_items_db=None, improvement_json=None, bots_dir=None, owner_author=None, out=None, json_out=None, profile=None):
    import datetime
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
    from common.fsutil import atomic_write_bytes
    atomic_write_bytes(out_path, _render_preview(result).encode('utf-8'))
    if json_path: atomic_write_bytes(json_path, (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return result

# ---------- ingest-orca & migrate-apply ----------
def _ingest_sources(orchestration_db=None, bot_items_db=None, bots_dir=None, profile=None):
    root = orca_root(profile)
    return {'orchestration_db': _abs(orchestration_db or os.environ.get('ORCA_ORCHESTRATION_DB') or os.path.join(root, 'orchestration.db')), 'bot_items_db': _abs(bot_items_db or os.environ.get('ORCA_BOT_ITEMS_DB') or os.path.join(root, 'bot-items.sqlite')), 'bots_dir': _abs(bots_dir or os.path.join(root, 'bots'))}
def _bot_name_map(bots_dir):
    out = {}
    if not bots_dir or not os.path.isdir(bots_dir): return out
    candidates = [os.path.join(bots_dir, 'bot', 'bot.json')]
    for name in os.listdir(bots_dir):
        if name.startswith('bot-'): candidates.append(os.path.join(bots_dir, name, 'bot.json'))
    files = sorted(p for p in candidates if os.path.isfile(p))
    for bf in files:
        try:
            with open(bf, 'r', encoding='utf-8') as fh: data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get('id'), str) and isinstance(data.get('name'), str): out[data['id']] = data['name']
        except (OSError, ValueError): pass
    return out
def _stat_sig(path):
    try: st = os.stat(path); return f'{st.st_mtime_ns}:{st.st_size}'
    except OSError: return None
def _source_sig(path):
    main = _stat_sig(path)
    if main is None: return None
    try:
        st = os.stat(path + '-wal')
        wal = f'{st.st_mtime_ns}:{st.st_size}' if st.st_size > 0 else f'-:{st.st_size}'
    except OSError:
        wal = '-'
    return f'{main}|{wal}'
_CURSOR_SCANNER = None
def _cursor_loads(raw):
    global _CURSOR_SCANNER
    if _fastjson is not None:
        try:
            if _CURSOR_SCANNER is None:
                _CURSOR_SCANNER = _fastjson.make_scanner(type('J', (), {'strict': True, 'object_hook': None, 'object_pairs_hook': None, 'parse_float': float, 'parse_int': int, 'parse_constant': lambda *a: None, 'memo': {}, 'parse_string': _fastjson.scanstring, 'parse_object': None, 'parse_array': None})())
            return _CURSOR_SCANNER(raw, 0)[0]
        except Exception as exc:
            raise ValueError(str(exc))
    return json.loads(raw)
def _cursor_dumps(obj):
    if _fastjson is not None and isinstance(obj, dict) and all(isinstance(k, str) for k in obj) and all(isinstance(v, (str, int, bool)) or v is None for v in obj.values()):
        parts = []
        for k in sorted(obj):
            v = obj[k]
            vs = _fastjson.encode_basestring(v) if isinstance(v, str) else (('true' if v else 'false') if isinstance(v, bool) else ('null' if v is None else str(int(v))))
            parts.append(_fastjson.encode_basestring(k) + ': ' + vs)
        return '{' + ', '.join(parts) + '}'
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
def _ingest_cursor(conn, key):
    row = _one(conn, "SELECT * FROM broadcast_cursors WHERE entity_type='issue' AND entity_key=?", (key,))
    return {'slot_key': row['slot_key'] or '', 'seen_hash': row['seen_hash'] or '', 'owner_ack_sha': row['owner_ack_sha'] or ''} if row is not None else {'slot_key': '', 'seen_hash': '', 'owner_ack_sha': ''}
def _ingest_set_cursor(conn, key, path, sig, cursor):
    now = now_iso()
    conn.execute("INSERT INTO broadcast_cursors(entity_type,entity_key,slot_key,seen_hash,owner_ack_sha,decided_note,updated_at) VALUES('issue',?,?,?,?,?,?) ON CONFLICT(entity_type,entity_key) DO UPDATE SET slot_key=excluded.slot_key, seen_hash=excluded.seen_hash, owner_ack_sha=excluded.owner_ack_sha, decided_note=excluded.decided_note, updated_at=excluded.updated_at", (key, path, sig or '', _cursor_dumps(cursor), 'ingest-orca', now))
def _node_export(orchestration_db, after_seq, after_updated):
    import subprocess, shutil
    node = shutil.which('node') or 'node'
    js = r'''
const {DatabaseSync} = require('node:sqlite');
try {
  const db = new DatabaseSync(process.argv[1], {readOnly: true});
  const has = (t) => { try { return !!db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name=?").get(t); } catch (e) { return false; } };
  let messages = [];
  if (has('messages')) { try { messages = db.prepare('SELECT * FROM messages WHERE sequence > ? ORDER BY sequence').all(Number(process.argv[2] || 0)); } catch (e) { messages = []; } }
  let dispatches = [];
  const afterUpd = String(process.argv[3] || '');
  if (has('worker_dispatches')) { try { dispatches = afterUpd ? db.prepare('SELECT * FROM worker_dispatches WHERE updated_at > ? ORDER BY updated_at, dispatch_id').all(afterUpd) : db.prepare('SELECT * FROM worker_dispatches ORDER BY updated_at, dispatch_id').all(); } catch (e) { dispatches = []; } }
  process.stdout.write(JSON.stringify({messages, dispatches}));
} catch (e) { process.stdout.write(JSON.stringify({messages: [], dispatches: [], error: String(e && e.message || e)})); }
'''
    proc = subprocess.run([node, '-e', js, orchestration_db, str(after_seq or 0), str(after_updated or '')], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30)
    if proc.returncode != 0: raise WorkLedgerError(f'orchestration export failed rc={proc.returncode}')
    data = json.loads(proc.stdout or '{}')
    if data.get('error'): raise WorkLedgerError(f'orchestration export error: {data["error"]}')
    return data
def _payload_of(msg):
    raw = msg.get('payload')
    if isinstance(raw, dict): return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw); return val if isinstance(val, dict) else {}
        except ValueError: return {}
    return {}
def _pick(d, *names, default=None):
    if isinstance(d, dict):
        for n in names:
            if n in d and d[n] is not None: return d[n]
    return default
def _ticket_by_message_ref(conn, ref):
    if ref is None: return None
    s = str(ref).strip()
    if not s: return None
    t = _one(conn, 'SELECT * FROM tickets WHERE handoff_msg_id=? ORDER BY updated_at DESC, id DESC LIMIT 1', (s,))
    if t is not None: return t
    d = _dedupe_get(conn, f'msg:{s}')
    ek = d.get('entity_key') if d else None
    if isinstance(ek, str) and ek.startswith('ticket:'):
        t = _one(conn, 'SELECT * FROM tickets WHERE id=?', (ek[7:],))
        if t is not None: return t
    return _one(conn, 'SELECT * FROM tickets WHERE id=?', (s,))
def _ingest_nonrecorded(conn, mid, reason, ts):
    r = reason or 'not_recorded'
    if r.startswith('anchor_conflict:'):
        _dedupe_put(conn, f'msg:{mid}', 'c1', f'anchor_conflict:{mid}', ts)
        return f'ignored_anchor_conflict:{r}'
    if r.startswith('illegal_state_transition:'):
        return f'ignored_illegal_state:{r}'
    if r.startswith('duplicate_') or r == 'lifecycle_rejection_already_finished':
        _dedupe_put(conn, f'msg:{mid}', 'c1', f'duplicate:{mid}', ts)
        return 'duplicate'
    if r == 'run_not_found':
        _dedupe_put(conn, f'msg:{mid}', 'c1', f'ignored_run_not_found:{mid}', ts)
        return f'ignored_run_not_found:{r}'
    if r.startswith(('review_identity_conflict', 'review_round_cap_exceeded', 'invalid_', 'escalate_marker_not_delivered')):
        _dedupe_put(conn, f'msg:{mid}', 'c1', f'ignored_deterministic:{mid}', ts)
        return f'ignored_deterministic:{r}'
    return r
def _ingest_message(conn, msg, bot_map, bot_filter, ts, audit_log=None):
    mid = msg.get('id')
    if mid is None: return 'ignored_no_id'
    if _dedupe_get(conn, f'msg:{mid}'): return 'duplicate'
    payload = _payload_of(msg); body = msg.get('body') or ''; subject = msg.get('subject') or ''
    from_handle = _pick(msg, 'from_handle', 'fromHandle', default='') or ''
    to_handle = _pick(msg, 'to_handle', 'toHandle', default='') or ''
    if bot_filter:
        names = {str(x).strip() for x in bot_filter if str(x).strip()}; bot_names = set()
        for h in (from_handle, to_handle, _pick(payload, 'bot_name', 'botName'), _pick(payload, 'owner_bot', 'ownerBot')):
            if h: bot_names.add(bot_map.get(h, str(h))); bot_names.add(str(h))
        if not (names & bot_names): return 'filtered_out'
    envp = payload.get('env') if isinstance(payload.get('env'), dict) else {}
    is_auto = bool(_pick(payload, 'is_automation', 'isAutomation') or envp.get('is_automation') or _pick(payload, 'automationId', 'automation_id') or envp.get('automation_id'))
    auto_id = _pick(payload, 'automationId', 'automation_id') or envp.get('automation_id')
    script = _pick(payload, 'script'); command = _pick(payload, 'command') or ''
    sys_res = classify_system_job(payload, from_handle=from_handle, env=envp, script=script, is_automation=is_auto, automation_id=auto_id, command=command)
    if sys_res['system']:
        record_system_event(conn, payload, from_handle=from_handle, env=envp, script=script, is_automation=is_auto, automation_id=auto_id, command=command, entity_key=f'msg:{mid}', dispatch_id=_pick(payload, 'dispatch_id', 'dispatchId'))
        _dedupe_put(conn, f'msg:{mid}', 'c1', f'system:{sys_res["label"]}', ts)
        return f'system_skipped:{sys_res["label"]}'
    kind = str(msg.get('type') or _pick(payload, 'kind', 'operation') or '').strip(); k = kind.lower(); out = None
    if k in ('item_add', 'bot_item_add', 'explicit_item_add'):
        out = record_explicit_item_add(conn, title=_pick(payload, 'title') or subject, item_id=_pick(payload, 'item_id', 'itemId'), project_id=_pick(payload, 'project_id', 'projectId'), milestone_id=_pick(payload, 'milestone_id', 'milestoneId'), owner=_pick(payload, 'owner') or 'Planner', event_id=f'msg:{mid}', is_automation=is_auto, automation_id=auto_id, source_channel='c1', audit_log=audit_log)
    elif k == 'ticket_create':
        out = record_ticket_create(conn, issue_id=_pick(payload, 'issue_id', 'issueId'), from_bot=_pick(payload, 'from_bot', 'fromBot') or 'Planner', to_bot=_pick(payload, 'to_bot', 'toBot') or 'Lead', title=_pick(payload, 'title') or subject, status=_pick(payload, 'status') or 'working', wait_kind=_pick(payload, 'wait_kind', 'waitKind'), ticket_id=_pick(payload, 'ticket_id', 'ticketId'), session_scope=_pick(payload, 'session_scope', 'sessionScope'), request_id=_pick(payload, 'request_id', 'requestId'), orca_chat_id=_pick(payload, 'chat_id', 'chatId'), orca_item_id=_pick(payload, 'item_id', 'itemId'), dedupe_key=_pick(payload, 'dedupe_key', 'dedupeKey'), source_channel='c1')
    elif k in ('handoff', 'rollover_relay', 'worker_handoff'):
        out = record_handoff(conn, from_bot=_pick(payload, 'from_bot', 'fromBot') or bot_map.get(from_handle, 'Planner'), to_bot=_pick(payload, 'to_bot', 'toBot') or 'Lead', subject=_pick(payload, 'subject') or subject, body=_pick(payload, 'body') or body, item_id=_pick(payload, 'item_id', 'itemId'), issue_id=_pick(payload, 'issue_id', 'issueId'), ticket_id=_pick(payload, 'ticket_id', 'ticketId'), chat_id=_pick(payload, 'chat_id', 'chatId'), session_id=_pick(payload, 'session_id', 'sessionId'), message_id=_pick(payload, 'message_id', 'messageId') or str(mid), dispatch_id=_pick(payload, 'dispatch_id', 'dispatchId'), dedupe_key=_pick(payload, 'dedupe_key', 'dedupeKey') or f'msg:{mid}', model=_pick(payload, 'model') or '', action=_pick(payload, 'action'), scope=_pick(payload, 'scope'), audit_log=audit_log)
    elif k in ('worker_start', 'dispatch_start', 'worker_dispatch'):
        out = record_worker_start(conn, item_id=_pick(payload, 'item_id', 'itemId'), ticket_id=_pick(payload, 'ticket_id', 'ticketId'), issue_id=_pick(payload, 'issue_id', 'issueId'), dispatch_id=_pick(payload, 'dispatch_id', 'dispatchId'), bot_name=_pick(payload, 'bot_name', 'botName') or bot_map.get(from_handle) or from_handle or 'Lead', action=_pick(payload, 'action') or 'A2', model=_pick(payload, 'model') or '', effort=_pick(payload, 'effort'), followup_of=_pick(payload, 'followup_of', 'followupOf'), resume=_pick(payload, 'resume'), attempt_no=_pick(payload, 'attempt_no', 'attemptNo') or 1, resumed_from=_pick(payload, 'resumed_from', 'resumedFrom'), round_no=_pick(payload, 'round_no', 'roundNo') or 1, stage=_pick(payload, 'stage') or '', head_sha=_pick(payload, 'head_sha', 'headSha') or '', dedupe_key=_pick(payload, 'dedupe_key', 'dedupeKey') or f'msg:{mid}', audit_log=audit_log)
    elif k in ('worker_done', 'worker_finish'):
        out = record_worker_done(conn, dispatch_id=_pick(payload, 'dispatch_id', 'dispatchId'), run_id=_pick(payload, 'run_id', 'runId'), outcome=_pick(payload, 'outcome') or 'succeeded', verdict_data=_pick(payload, 'verdict_data', 'verdictData'), task_id=_pick(payload, 'task_id', 'taskId'), lifecycle_rejection=bool(_pick(payload, 'lifecycle_rejection', 'lifecycleRejection')), acceptance_id=_pick(payload, 'acceptance_id', 'acceptanceId'))
    elif k in ('question', 'status'):
        p_sub = _pick(payload, 'subject'); p_body = _pick(payload, 'body')
        subj = p_sub if isinstance(p_sub, str) and p_sub else subject
        bdy = p_body if isinstance(p_body, str) and p_body else body
        anchors = (_parse_anchor_text((subj or '') + '\n' + (bdy or '')).get('anchors') or {})
        has_l1 = bool(anchors.get('issue_ids') or anchors.get('ticket_ids'))
        ctx_issue = _pick(payload, 'issue_id', 'issueId'); ctx_ticket = _pick(payload, 'ticket_id', 'ticketId')
        ctx_item = _pick(payload, 'item_id', 'itemId'); ctx_chat = _pick(payload, 'chat_id', 'chatId')
        has_ctx = any(v not in (None, '') for v in (ctx_issue, ctx_ticket, ctx_item, ctx_chat))
        ref = _pick(payload, 'requestId', 'request_id', 'botRequestNotice', 'bot_request_notice', 'replyToId', 'reply_to_id')
        if ref in (None, ''): ref = _pick(msg, 'reply_to', 'replyTo')
        ref_ticket = _ticket_by_message_ref(conn, ref) if ref not in (None, '') else None
        if not (has_l1 or has_ctx or ref_ticket is not None): return 'ignored_unclassified'
        out = record_handoff(conn, from_bot=_pick(payload, 'from_bot', 'fromBot') or bot_map.get(from_handle, 'Planner'), to_bot=_pick(payload, 'to_bot', 'toBot') or 'Lead', subject=subj, body=bdy, item_id=ctx_item, issue_id=ctx_issue, ticket_id=(ctx_ticket or (ref_ticket['id'] if ref_ticket is not None and not has_l1 else None)), chat_id=ctx_chat, session_id=_pick(payload, 'session_id', 'sessionId'), message_id=str(mid), dedupe_key=f'msg:{mid}', audit_log=audit_log, handoff_link=(k == 'question'))
    elif k in ('escalation', 'worker_escalation'):
        out = record_escalation(conn, dispatch_id=_pick(payload, 'dispatch_id', 'dispatchId'), ticket_id=_pick(payload, 'ticket_id', 'ticketId'), issue_id=_pick(payload, 'issue_id', 'issueId'), item_id=_pick(payload, 'item_id', 'itemId'), category=_pick(payload, 'category'), text=_pick(payload, 'text') or body, chat_id=_pick(payload, 'chat_id', 'chatId'), session_id=_pick(payload, 'session_id', 'sessionId'), from_bot=_pick(payload, 'from_bot', 'fromBot') or bot_map.get(from_handle))
    elif k in ('bridge_route', 'bridge_status', 'bridge_disposition'):
        out = record_bridge_disposition(conn, body=_pick(payload, 'body') or body, ticket_id=_pick(payload, 'ticket_id', 'ticketId'), item_id=_pick(payload, 'item_id', 'itemId'), issue_id=_pick(payload, 'issue_id', 'issueId'), chat_id=_pick(payload, 'chat_id', 'chatId'))
    elif k in ('rollover_reply', 'reply'):
        out = record_rollover_reply(conn, reply_to_id=_pick(payload, 'reply_to_id', 'replyToId', 'reply_to', 'replyTo') or _pick(msg, 'reply_to', 'replyTo'), body=_pick(payload, 'body') or body, ticket_id=_pick(payload, 'ticket_id', 'ticketId'), chat_id=_pick(payload, 'chat_id', 'chatId'), session_id=_pick(payload, 'session_id', 'sessionId'))
    elif k in ('sidechat_handover', 'sidechathandover'):
        out = record_sidechat_handover(conn, reason=_pick(payload, 'reason'), item_id=_pick(payload, 'item_id', 'itemId'), ticket_id=_pick(payload, 'ticket_id', 'ticketId'), question_message_id=_pick(payload, 'question_message_id', 'questionMessageId'), chat_id=_pick(payload, 'chat_id', 'chatId'), session_id=_pick(payload, 'session_id', 'sessionId'))
    if out is None: return 'ignored_unclassified'
    if not out.get('recorded'): return _ingest_nonrecorded(conn, mid, out.get('reason'), ts)
    _dedupe_put(conn, f'msg:{mid}', out.get('source_channel') or 'ingest', out.get('entity_key') or f'msg:{mid}', ts)
    return 'recorded'
def _ingest_dispatch(conn, row, bot_map, bot_filter, ts, audit_log=None):
    did = _pick(row, 'dispatch_id', 'dispatchId')
    if not did: return 'ignored_no_dispatch_id'
    state = str(_pick(row, 'state', default='') or '').lower()
    handle = str(_pick(row, 'agent_terminal_handle', 'agentTerminalHandle', 'handle', default='') or '')
    dkey = f'dispatch:{did}:{state}'
    if _dedupe_get(conn, dkey): return 'duplicate'
    row_payload = dict(_payload_of(row))
    for k in ('kind', 'ack_kind', 'ackKind', 'type', 'operation', 'syntheticAck', 'synthetic_ack', 'syntheticWorkerAck', 'synthetic_worker_ack', 'from', 'from_handle', 'fromHandle'):
        if k in row and row.get(k) is not None: row_payload.setdefault(k, row[k])
    cls = classify_system_job(row_payload, from_handle=handle)
    if cls['system']:
        record_system_event(conn, row_payload, from_handle=handle, dispatch_id=did, entity_key=f'dispatch:{did}')
        _dedupe_put(conn, dkey, 'c2', f'dispatch:{did}', ts); return 'system_skipped'
    bot_name = _pick(row, 'bot_name', 'botName') or (bot_map.get(handle) if handle else None) or handle or 'Lead'
    if bot_filter:
        names = {str(x).strip() for x in bot_filter if str(x).strip()}
        candidates = {bot_name, handle, bot_map.get(handle, handle) if handle else ''}
        if not (names & {c for c in candidates if c}): return 'filtered_out'
    stage = str(_pick(row, 'stage', default='') or '')
    raw_action = _pick(row, 'action', 'action_kind', 'actionKind')
    action = str(raw_action) if raw_action in WORKER_ACTIONS else (stage if stage in WORKER_ACTIONS else 'A2')
    item_id = _pick(row, 'origin_item_id', 'originItemId', 'item_id', 'itemId')
    ticket_id = _pick(row, 'ticket_id', 'ticketId')
    issue_id = _pick(row, 'issue_id', 'issueId')
    direct_anchor = any(v not in (None, '') for v in (item_id, ticket_id, issue_id))
    followup_of = _pick(row, 'followup_of', 'followupOf')
    resumed_from = _pick(row, 'resumed_from', 'resumedFrom', 'origin_dispatch_id', 'originDispatchId', 'parent_dispatch_id', 'parentDispatchId')
    if item_id is None and ticket_id is None and issue_id is None:
        for rel in (resumed_from, followup_of):
            if not rel: continue
            prev = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (rel,))
            if prev is not None:
                issue_id = issue_id or prev.get('issue_id'); ticket_id = ticket_id or prev.get('ticket_id'); break
    if item_id is None and ticket_id is None and issue_id is None and not direct_anchor:
        return 'ignored_unanchored'
    kwargs = dict(item_id=item_id, ticket_id=ticket_id, issue_id=issue_id, dispatch_id=did, bot_name=bot_name, action=action, model=_pick(row, 'model') or '', effort=_pick(row, 'effort'), review_level=_pick(row, 'review_level', 'reviewLevel'), followup_of=followup_of, resume=_pick(row, 'resume'), attempt_no=_pick(row, 'attempt_no', 'attemptNo') or 1, resumed_from=resumed_from, round_no=_pick(row, 'round_no', 'roundNo') or 1, stage=stage, head_sha=_pick(row, 'head_sha', 'headSha') or '', session_id=_pick(row, 'session_id', 'sessionId'), audit_log=audit_log)
    if state in ('ready', 'running', 'started', 'active', 'in_progress', 'pending'):
        out = record_worker_start(conn, dedupe_key=dkey, **kwargs)
    else:
        if state in ('succeeded', 'completed', 'done', 'ok'): outcome, expected = 'succeeded', 'ok'
        elif state in ('failed', 'error', 'stopped', 'stopped_no_report', 'canceled'): outcome, expected = 'failed', 'error'
        elif state in ('blocked', 'needs_owner', 'escalated'): outcome, expected = 'blocked', 'blocked'
        else: return f'ignored_state:{state}'
        if _one(conn, 'SELECT id FROM worker_runs WHERE dispatch_id=?', (did,)) is None:
            out = record_worker_start(conn, dedupe_key=f'dispatch:{did}:start-auto', **kwargs)
            if not out.get('recorded'): return out.get('reason') or 'not_recorded'
        out = record_worker_done(conn, dispatch_id=did, outcome=outcome)
        if not out.get('recorded') and out.get('reason') == 'duplicate_worker_done':
            run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (did,))
            if run is not None and run.get('verdict') == expected:
                out = _outcome(True, None, 'L2', f'worker_run:{run["id"]}', run['verdict'], ['worker_runs'])
    if not out.get('recorded'):
        reason = out.get('reason') or 'not_recorded'
        if reason.startswith(('anchor_conflict:', 'illegal_state_transition:', 'invalid_', 'review_identity_conflict', 'review_round_cap_exceeded')):
            _dedupe_put(conn, dkey, 'c2', f'ignored_dispatch:{did}', ts)
            return f'ignored_deterministic:{reason}'
        return reason
    _dedupe_put(conn, dkey, 'c2', out.get('entity_key') or f'dispatch:{did}', ts)
    return 'recorded'
class _ItemRollback(Exception): pass
def _ingest_bot_items(conn, bot_items_db, bot_map, bot_filter, after_ts, ts, audit_log=None):
    stats = {'items': 0, 'recorded': 0, 'skipped': 0, 'rejected': 0, 'failed': False, 'max_updated_at': after_ts or ''}
    if not os.path.isfile(bot_items_db): return stats
    ro = _sqlite_ro(bot_items_db, 'bot-items-db')
    try:
        ro.execute('BEGIN')
        cols = {r[1] for r in ro.execute('PRAGMA table_info(items)').fetchall()}
        if not cols: return stats
        if after_ts and 'updated_at' in cols:
            rows = [dict(r) for r in ro.execute('SELECT * FROM items WHERE updated_at >= ? ORDER BY number', (after_ts,)).fetchall()]
        else:
            rows = [dict(r) for r in ro.execute('SELECT * FROM items ORDER BY number').fetchall()]
        ro.execute('COMMIT')
    finally: ro.close()
    names = {str(x).strip() for x in (bot_filter or []) if str(x).strip()}
    for it in rows:
        upd = str(it.get('updated_at') or '')
        if after_ts and upd < after_ts: continue
        owner_raw = it.get('owner_bot_id'); owner_bot = bot_map.get(owner_raw, owner_raw)
        if names and not (names & {str(c) for c in (owner_raw, owner_bot) if c is not None}): continue
        n = it.get('number'); status = it.get('status')
        if n is None or status not in ('planned', 'working', 'waiting', 'needs_you', 'done', 'canceled'):
            stats['skipped'] += 1; stats['rejected'] += 1
            if upd > stats['max_updated_at']: stats['max_updated_at'] = upd
            continue
        stats['items'] += 1
        dkey = f'botitem:{n}:{status}:{upd}'
        if _dedupe_get(conn, dkey):
            stats['skipped'] += 1
            if upd > stats['max_updated_at']: stats['max_updated_at'] = upd
            continue
        try:
            if _resolve_issue_by_item(conn, n) is None:
                if status not in ACTIVE_ITEM_STATUSES:
                    _dedupe_put(conn, dkey, 'ingest', f'item:{n}', ts); stats['skipped'] += 1; stats['rejected'] += 1
                    if upd > stats['max_updated_at']: stats['max_updated_at'] = upd
                    continue
                try:
                    with tx(conn):
                        out = record_explicit_item_add(conn, title=it.get('title') or '', item_id=n, owner=bot_map.get(it.get('owner_bot_id'), 'Planner'), event_id=f'botitem:{n}')
                        if not out.get('recorded'): raise _ItemRollback(out)
                        out = record_bot_item_status(conn, item_id=n, to_status=status, note=it.get('title') or '', source_channel='c2', ts=ts, audit_log=audit_log)
                        if not out.get('recorded'): raise _ItemRollback(out)
                except _ItemRollback as rb: out = rb.args[0]
                except Exception: out = _outcome(False, 'ingest_error', 'L2', f'item:{n}', None, [])
            else:
                out = record_bot_item_status(conn, item_id=n, to_status=status, note=it.get('title') or '', source_channel='c2', ts=ts, audit_log=audit_log)
        except Exception:
            out = _outcome(False, 'ingest_error', 'L2', f'item:{n}', None, [])
        if not out.get('recorded'):
            reason = str(out.get('reason') or '')
            if reason.startswith(('anchor_conflict:', 'illegal_state_transition:', 'invalid_', 'duplicate_', 'review_identity_conflict', 'review_round_cap_exceeded')):
                _dedupe_put(conn, dkey, 'ingest', f'ignored_botitem:{n}:{reason}', ts)
                stats['skipped'] += 1; stats['rejected'] += 1
                if upd > stats['max_updated_at']: stats['max_updated_at'] = upd
                continue
            stats['failed'] = True; stats['skipped'] += 1; continue
        _dedupe_put(conn, dkey, 'c2', out.get('entity_key') or f'item:{n}', ts)
        stats['recorded'] += 1
        if upd > stats['max_updated_at']: stats['max_updated_at'] = upd
    return stats
def ingest_orca(quick=False, bot_filter=None, orchestration_db=None, bot_items_db=None, bots_dir=None, db_path=None, profile=None, audit_log=None):
    sources = _ingest_sources(orchestration_db, bot_items_db, bots_dir, profile)
    target = _abs(db_path or default_db_path(profile))
    if not os.path.exists(target): raise WorkLedgerError(f'database not found: {target}; run init first')
    sig_o = _source_sig(sources['orchestration_db']); sig_b = _source_sig(sources['bot_items_db'])
    need_o = sig_o is not None; need_b = sig_b is not None
    names = [str(x).strip() for x in (bot_filter or []) if str(x).strip()]
    scope = ('filter:' + ','.join(sorted(set(names)))) if names else 'all'
    ckey_o = 'ingest:orchestration' if scope == 'all' else 'ingest:orchestration:' + scope
    ckey_b = 'ingest:bot-items' if scope == 'all' else 'ingest:bot-items:' + scope
    ro = _sqlite_ro(target, 'work-ledger-db')
    try:
        _ensure(ro)
        c_o = _ingest_cursor(ro, ckey_o) if need_o else None; c_b = _ingest_cursor(ro, ckey_b) if need_b else None
    except Exception:
        ro.close(); raise
    zero_summary = {'messages': 0, 'dispatches': 0, 'system_skipped': 0, 'recorded': 0, 'duplicates': 0, 'ignored': 0, 'filtered_out': 0, 'errors': 0, 'anchor_conflicts': 0}
    all_same = (not need_o or sig_o == c_o['seen_hash']) and (not need_b or sig_b == c_b['seen_hash'])
    if all_same and (quick or need_o or need_b):
        ro.close()
        return {'tool': 'work_ledger', 'mode': 'ingest-orca', 'quick': quick, 'noop': True, 'changed': False, 'recorded': 0, 'skipped': 0, 'summary': dict(zero_summary), 'sources': {'orchestration_db': sources['orchestration_db'], 'bot_items_db': sources['bot_items_db']}}
    ro.close(); ro = None
    lock_fh = None
    try:
        if os.environ.get('ORCA_WORK_LEDGER_LOCK_HELD') != '1':
            import fcntl
            try:
                lock_fh = open(target + '.ingest.lock', 'a+')
                try: fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError: return {'tool': 'work_ledger', 'mode': 'ingest-orca', 'quick': quick, 'noop': True, 'locked': True, 'changed': False, 'recorded': 0, 'skipped': 0}
            except OSError: lock_fh = None
        conn = connect(target, writable=True)
        try:
            now = now_iso(); bot_map = _bot_name_map(sources['bots_dir'])
            cur_o = _ingest_cursor(conn, ckey_o) if need_o else None; cur_b = _ingest_cursor(conn, ckey_b) if need_b else None
            o_state = {}
            if cur_o and cur_o['owner_ack_sha']:
                try: o_state = _cursor_loads(cur_o['owner_ack_sha'])
                except ValueError: o_state = {}
            b_state = {}
            if cur_b and cur_b['owner_ack_sha']:
                try: b_state = _cursor_loads(cur_b['owner_ack_sha'])
                except ValueError: b_state = {}
            summary = {'messages': 0, 'dispatches': 0, 'system_skipped': 0, 'recorded': 0, 'duplicates': 0, 'ignored': 0, 'filtered_out': 0, 'errors': 0, 'anchor_conflicts': 0}
            max_seq = int(o_state.get('seq') or 0); max_updated = str(o_state.get('updated_at') or '')
            if need_o and sig_o != cur_o['seen_hash']:
                failed_o = False
                try:
                    data = _node_export(sources['orchestration_db'], max_seq, max_updated)
                except Exception:
                    summary['errors'] += 1; summary['failed'] = True; data = None; failed_o = True
                if data is not None:
                    try:
                        with tx(conn):
                            for msg in data.get('messages') or []:
                                summary['messages'] += 1
                                try:
                                    res = _ingest_message(conn, msg, bot_map, names, now, audit_log=audit_log)
                                    if res.startswith('system_skipped'): summary['system_skipped'] += 1
                                    elif res == 'duplicate': summary['duplicates'] += 1
                                    elif res == 'filtered_out': summary['filtered_out'] += 1
                                    elif res == 'recorded': summary['recorded'] += 1
                                    elif res.startswith('ignored_'):
                                        summary['ignored'] += 1
                                        if res.startswith('ignored_anchor_conflict:'): summary['anchor_conflicts'] += 1
                                    else: summary['ignored'] += 1; failed_o = True
                                    if res in ('recorded', 'duplicate') or res.startswith('system_skipped') or res.startswith('ignored_'):
                                        seq = int(msg.get('sequence') or 0)
                                        if seq > max_seq: max_seq = seq
                                except Exception: summary['errors'] += 1; failed_o = True
                            for disp in data.get('dispatches') or []:
                                summary['dispatches'] += 1
                                try:
                                    res = _ingest_dispatch(conn, disp, bot_map, names, now, audit_log=audit_log)
                                    if res == 'system_skipped': summary['system_skipped'] += 1
                                    elif res == 'duplicate': summary['duplicates'] += 1
                                    elif res == 'filtered_out': summary['filtered_out'] += 1
                                    elif res == 'recorded': summary['recorded'] += 1
                                    elif res.startswith('ignored_'):
                                        summary['ignored'] += 1
                                        if res.startswith('ignored_anchor_conflict:'): summary['anchor_conflicts'] += 1
                                    else: summary['ignored'] += 1; failed_o = True
                                    if res in ('recorded', 'duplicate', 'system_skipped') or res.startswith('ignored_'):
                                        upd = str(disp.get('updated_at') or '')
                                        if upd > max_updated: max_updated = upd
                                except Exception: summary['errors'] += 1; failed_o = True
                            if not failed_o:
                                _ingest_set_cursor(conn, ckey_o, sources['orchestration_db'], sig_o, {'seq': max_seq, 'updated_at': max_updated})
                    except Exception:
                        summary['errors'] += 1; summary['failed'] = True; failed_o = True
                if failed_o: summary['failed'] = True
            if need_b and sig_b != cur_b['seen_hash']:
                after_ts = str(b_state.get('updated_at') or '')
                try:
                    with tx(conn):
                        bstats = _ingest_bot_items(conn, sources['bot_items_db'], bot_map, names, after_ts, now, audit_log=audit_log)
                        if not bstats.get('failed'):
                            _ingest_set_cursor(conn, ckey_b, sources['bot_items_db'], sig_b, {'updated_at': bstats['max_updated_at']})
                        else:
                            summary['failed'] = True
                    summary['bot_items'] = bstats; summary['recorded'] += bstats['recorded']
                except Exception:
                    summary['errors'] += 1; summary['failed'] = True
            return {'tool': 'work_ledger', 'mode': 'ingest-orca', 'quick': quick, 'noop': False, 'changed': True, 'recorded': summary['recorded'], 'skipped': summary['system_skipped'] + summary['duplicates'] + summary['ignored'] + summary['filtered_out'], 'summary': summary, 'sources': {'orchestration_db': sources['orchestration_db'], 'bot_items_db': sources['bot_items_db']}}
        finally: conn.close()
    finally:
        if lock_fh is not None:
            try: lock_fh.close()
            except OSError: pass
def migrate_apply(db_path=None, mr_ledger_db=None, bot_items_db=None, improvement_json=None, bots_dir=None, owner_author=None, preview_json=None, report_md=None, audit_log=None, profile=None):
    import datetime
    defaults = _default_migration_sources(profile)
    paths = {'mr_ledger_db': _abs(mr_ledger_db or defaults['mr_ledger_db']), 'bot_items_db': _abs(bot_items_db or defaults['bot_items_db']), 'improvement_json': _abs(improvement_json or defaults['improvement_json']), 'bots_dir': _abs(bots_dir or defaults['bots_dir'])}
    owner = resolve_owner_author(owner_author, profile)
    target = _abs(db_path or default_db_path(profile))
    src_paths = [paths['mr_ledger_db'], paths['bot_items_db'], paths['improvement_json']]
    pj = _safe_output_path(preview_json, '--preview-json', src_paths, bots_dir=paths['bots_dir']) if preview_json else None
    rm = _safe_output_path(report_md, '--report-md', src_paths, json_out=pj, bots_dir=paths['bots_dir']) if report_md else None
    loaded = _load_sources(paths); generated_at = datetime.datetime.now(datetime.timezone.utc); now = generated_at.strftime('%Y-%m-%dT%H:%M:%SZ')
    ch2 = _build_chapter2(loaded['active_items'], loaded['meta_by_num'], loaded['bot_map'])
    ch3 = _build_chapter3(loaded['imp_items'], loaded['all_items'])
    ch4 = _build_chapter4(loaded['mr_rows'], loaded['active_items'], owner, generated_at)
    init_db(target); conn = connect(target, writable=True)
    created = {'projects': 0, 'milestones': 0, 'issues': 0, 'tickets': 0, 'mrs': 0, 'issue_mrs': 0, 'acceptances': 0, 'inbox_candidates': 0}
    try:
        with tx(conn):
            for p in SEED_PROJECTS:
                if _one(conn, 'SELECT id FROM projects WHERE id=?', (p[0],)) is None:
                    conn.execute('INSERT INTO projects(id,name,kind,description,created_at,updated_at) VALUES(?,?,?,?,?,?)', (*p, now, now)); created['projects'] += 1
            for m in SEED_MILESTONES:
                if _one(conn, 'SELECT id FROM milestones WHERE id=?', (m[0],)) is None:
                    conn.execute('INSERT INTO milestones(id,project_id,title,goal,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)', (*m, 'open', now, now)); created['milestones'] += 1
            inbox_id = inbox_project_id(conn); item_to_issue = {}
            for c in ch2['candidates']:
                iid = f"MIG-{c['candidate_id']}"
                to_inbox = bool(c.get('mapping_conflict')) or c['project_id'] == 'misc' or bool(c.get('unmapped_reason'))
                proj = inbox_id if to_inbox else c['project_id']; ms = None if to_inbox else c['milestone_id']
                if ms and _one(conn, 'SELECT id FROM milestones WHERE id=?', (ms,)) is None: ms = None
                if _one(conn, 'SELECT id FROM issues WHERE id=?', (iid,)) is None:
                    _insert(conn, 'issues', {'id': iid, 'project_id': proj, 'milestone_id': ms, 'title': c['title'], 'summary': f"migrated {c['candidate_id']} items={c['orca_item_ids']}", 'status': c['suggested_issue_status'], 'remote_issue_ref': None, 'owner_card_item_id': c['primary_item_id'], 'rehome_candidate': 1 if to_inbox else 0, 'rehome_status': 'pending' if to_inbox else None, 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None})
                    created['issues'] += 1
                    if to_inbox:
                        created['inbox_candidates'] += 1
                        if _audit_enabled(audit_log): _audit_record(audit_log, {'ts': now, 'action': 'migrate_inbox_candidate', 'issue_id': iid, 'candidate_id': c['candidate_id'], 'reason': c.get('unmapped_reason') or 'mapping_conflict'})
                for idx, n in enumerate(c['orca_item_ids'], 1):
                    item_to_issue[n] = iid; tid = f'MIG-T-{n}'
                    if _one(conn, 'SELECT id FROM tickets WHERE id=?', (tid,)) is not None: continue
                    it = loaded['all_items'].get(n, {}); ist = it.get('status') or 'planned'; meta = loaded['meta_by_num'].get(n, {})
                    tstatus = 'working'; wk = None
                    if ist == 'waiting': tstatus = 'waiting'; wk = protocols.normalize_wait_kind((meta.get('wait_kind') or '').strip()) or 'in_flight'
                    elif ist == 'needs_you': tstatus = 'needs_you'
                    owner_bot = protocols.normalize_bot_name(loaded['bot_map'].get(it.get('owner_bot_id'), 'Planner')); to_bot = 'Lead' if owner_bot == 'Planner' else owner_bot
                    _insert(conn, 'tickets', {'id': tid, 'issue_id': iid, 'seq': idx, 'from_bot': owner_bot, 'to_bot': to_bot, 'title': c['title'] or (it.get('title') or ''), 'status': tstatus, 'wait_kind': wk, 'wait_until': meta.get('wait_until') if tstatus == 'waiting' else None, 'wait_reason': (meta.get('wait_kind') or None) if tstatus == 'waiting' else None, 'expected_scope': 'medium', 'orca_item_id': n, 'orca_chat_id': None, 'session_scope': None, 'request_id': None, 'handoff_msg_id': None, 'latest_note': f'migrated item {n}', 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None}); created['tickets'] += 1
            for row in loaded['mr_rows']:
                repo, iid_mr = row['repo'], row['iid']; key = f'{repo}#{iid_mr}'
                if _one(conn, 'SELECT repo FROM mrs WHERE repo=? AND iid=?', (repo, iid_mr)) is None:
                    author = row.get('author') or ''; role = 'owner' if author == owner else 'collaborator'
                    vals = {k: (row.get(k) if row.get(k) is not None else (None if k == 'merged_at' else '')) for k in MR_FIELDS}
                    vals.update(repo=repo, iid=iid_mr, state=row['state'], draft=row.get('draft') or 0, author=author, author_role=role, updated_at=row.get('updated_at') or now, last_synced_at=row.get('last_synced_at') or now, source_branch=row.get('source_branch') or '', target_branch=row.get('target_branch') or '', reviewers=row.get('reviewers') or '', unresolved_threads=row.get('unresolved_threads') or 0)
                    for k in ('files_changed', 'prod_added', 'prod_deleted', 'test_added', 'test_deleted'):
                        if not isinstance(vals.get(k), int): vals[k] = 0
                    _insert(conn, 'mrs', vals); created['mrs'] += 1
                for raw in _parse_json_list(row.get('linked_item_ids'), f'mr-ledger-db mrs.linked_item_ids {key}'):
                    try: num = int(raw)
                    except (TypeError, ValueError): continue
                    issue_id = item_to_issue.get(num)
                    if issue_id is None:
                        iss = _resolve_issue_by_item(conn, num); issue_id = iss['id'] if iss else None
                    if issue_id is None: continue
                    if _one(conn, 'SELECT 1 AS x FROM issue_mrs WHERE issue_id=? AND mr_repo=? AND mr_iid=?', (issue_id, repo, iid_mr)) is None:
                        conn.execute('INSERT INTO issue_mrs(issue_id,mr_repo,mr_iid,relation,anchor_level,evidence,created_at) VALUES(?,?,?,?,?,?,?)', (issue_id, repo, iid_mr, 'deliverable', 'L2', f'migrate:item_id={num}', now)); created['issue_mrs'] += 1
            for r in ch3['acceptances']:
                aid = f"MIG-IMP-{r['improvement_id']}"
                if _one(conn, 'SELECT id FROM acceptances WHERE id=?', (aid,)) is not None: continue
                num = r.get('item_number'); issue_id = item_to_issue.get(num) if num is not None else None
                if issue_id is None and num is not None:
                    iss = _resolve_issue_by_item(conn, num); issue_id = iss['id'] if iss else None
                if issue_id is None:
                    issue_id = f"MIG-IMP-ISSUE-{r['improvement_id']}"
                    if _one(conn, 'SELECT id FROM issues WHERE id=?', (issue_id,)) is None:
                        _insert(conn, 'issues', {'id': issue_id, 'project_id': inbox_id, 'milestone_id': None, 'title': r.get('title') or f"improvement {r['improvement_id']}", 'summary': f"migrated improvement {r['improvement_id']}", 'status': 'open', 'remote_issue_ref': None, 'owner_card_item_id': None, 'rehome_candidate': 1, 'rehome_status': 'pending', 'rehomed_to': None, 'rehomed_at': None, 'reopen_count': 0, 'created_at': now, 'updated_at': now, 'closed_at': None}); created['issues'] += 1; created['inbox_candidates'] += 1
                _insert(conn, 'acceptances', {'id': aid, 'issue_id': issue_id, 'milestone_id': None, 'kind': 'ab_eval', 'title': f"[improvement:{r['improvement_id']}] {r.get('title') or ''}", 'criteria': f"stage={r['stage']} classification={r['classification']}", 'status': r['acceptance_status'], 'required': 0, 'mr_repo': None, 'mr_iid': None, 'baseline_a': None, 'measured_b': None, 'metrics_json': json.dumps({'stage': r['stage'], 'classification': r['classification'], 'item_id': r.get('item_id')}, ensure_ascii=False, sort_keys=True), 'evidence_ref': f"improvement:{r['improvement_id']}", 'due_at': None, 'created_at': now, 'updated_at': now, 'verified_at': None}); created['acceptances'] += 1
        changed = sum(created.values())
        stale = [{'repo': r['repo'], 'iid': r['iid'], 'author': r['author'], 'age_days': r.get('age_days'), 'updated_at': r['updated_at'], 'action': 'owner_confirm_cleanup_no_auto_close'} for r in ch4['owner_confirm_cleanup']]
        result = {'tool': 'work_ledger', 'mode': 'migrate-apply', 'schema_version': SCHEMA_VERSION, 'generated_at': now, 'db': target, 'changed': changed, 'noop': changed == 0, 'created': created, 'conflicts_inbox': [{'candidate_id': c['candidate_id'], 'orca_item_ids': c['orca_item_ids'], 'reason': c.get('unmapped_reason') or 'mapping_conflict'} for c in ch2['candidates'] if c.get('mapping_conflict') or c.get('unmapped_reason')], 'stale_open_mrs': stale, 'sources': loaded['sources'], 'zero_pollution': all(s['unchanged'] for s in loaded['sources'].values()), 'outputs': {'preview_json': pj, 'report_md': rm}}
        if pj:
            from common.fsutil import atomic_write_bytes
            atomic_write_bytes(pj, (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        if rm:
            lines = ['# 统一工作台账 Stage 2 迁移报告', '', f"- 生成时间: {now}", f"- 目标 DB: `{target}`", f"- changed={changed} noop={str(result['noop']).lower()}", f"- created: {json.dumps(created, ensure_ascii=False, sort_keys=True)}", '', '## 冲突/未映射入 Inbox 候选', '']
            lines += [f"- {c['candidate_id']} items={c['orca_item_ids']}: {_md_cell(c['reason'])}" for c in result['conflicts_inbox']] or ['- 无']
            lines += ['', '## 超 30 天 Owner Open MR（仅列清单，不自动关闭）', '']
            lines += [f"- {r['repo']}#{r['iid']} author={r['author']} age_days={r['age_days']} updated_at={r['updated_at']}" for r in stale] or ['- 无']
            lines += ['', '## 源零污染', ''] + [f"- {k}: unchanged={str(v['unchanged']).lower()}" for k, v in loaded['sources'].items()]
            from common.fsutil import atomic_write_bytes
            atomic_write_bytes(rm, ('\n'.join(lines).rstrip() + '\n').encode('utf-8'))
        return result
    finally: conn.close()


# ---------- Item 610: test_deliverable + review-submit + SQLite review queries ----------
def _json_obj(raw):
    if isinstance(raw, dict): return raw
    if not raw: return {}
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _test_min_rounds(criteria, env=None):
    crit = _json_obj(criteria)
    mr = crit.get('min_rounds')
    if isinstance(mr, int) and not isinstance(mr, bool) and mr >= 1: return mr
    try:
        cand = int(mr)
        if cand >= 1: return cand
    except (TypeError, ValueError):
        pass
    return 2 if str(crit.get('env') or env or '') == 'tester_bot' else 1


def _pick_test_acceptance(conn, issue_id, env=None, acceptance_id=None):
    if acceptance_id:
        row = _one(conn, "SELECT rowid AS _rowid,* FROM acceptances WHERE id=? AND issue_id=? AND kind='test_deliverable'", (str(acceptance_id), str(issue_id)))
        if row is None: raise WorkLedgerError(f'test_deliverable acceptance not found: {acceptance_id!r}')
        return row
    rows = _all(conn, "SELECT rowid AS _rowid,* FROM acceptances WHERE issue_id=? AND kind='test_deliverable' ORDER BY rowid", (str(issue_id),))
    if not rows: return None
    def rank(row):
        crit = _json_obj(row.get('criteria'))
        req = 0 if row.get('required') == 1 else 1
        env_ok = 0 if env and str(crit.get('env') or '') == str(env) else 1
        return (req, env_ok, row.get('_rowid') or 0)
    row = min(rows, key=rank)
    row.pop('_rowid', None)
    return row


def record_test_deliverable(conn, *, issue_id, head_sha, env, rounds, passed, failed, cmd='', evidence='', acceptance_id=None):
    _enum('test env', env, TEST_ENVS)
    if not isinstance(head_sha, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', head_sha.strip()):
        raise WorkLedgerError(f'invalid head_sha: {head_sha!r}; expected 40-char git sha')
    head_sha = head_sha.strip().lower()
    rounds = _int_pos('rounds', rounds)
    passed = _int_pos('passed', passed, 0)
    failed = _int_pos('failed', failed, 0)
    cmd = str(cmd or '')
    evidence = str(evidence or '').strip()
    if not evidence: raise WorkLedgerError('evidence path is required for test_deliverable')
    now = now_iso()
    with tx(conn):
        _get(conn, 'issues', str(issue_id))
        acc = _pick_test_acceptance(conn, issue_id, env=env, acceptance_id=acceptance_id)
        if acc is None:
            raise WorkLedgerError(f'test_deliverable acceptance not found for issue {issue_id}; run acceptance add --kind test_deliverable first')
        crit = _json_obj(acc.get('criteria'))
        min_rounds = _test_min_rounds(acc.get('criteria'), env)
        passed_run = (failed == 0 and rounds >= min_rounds)
        status = 'passed' if passed_run else ('failed' if failed > 0 else 'in_progress')
        metrics = {'head_sha': head_sha, 'env': env, 'rounds': rounds, 'passed': passed, 'failed': failed, 'cmd': cmd, 'recorded_at': now}
        if crit.get('env') and crit.get('env') != env: metrics['criteria_env'] = crit.get('env')
        fields = {'status': status, 'metrics_json': json.dumps(metrics, ensure_ascii=False, sort_keys=True),
                  'evidence_ref': evidence,
                  'measured_b': f'head_sha={head_sha};env={env};rounds={rounds};passed={passed};failed={failed}',
                  'verified_at': now if status == 'passed' else None, 'updated_at': now}
        _update(conn, 'acceptances', {'id': acc['id']}, fields)
        return _one(conn, 'SELECT * FROM acceptances WHERE id=?', (acc['id'],))


def check_test_deliverable_gate(conn, *, issue_id, head_sha=None, env=None, allow_waived=False):
    rows = _all(conn, "SELECT * FROM acceptances WHERE issue_id=? AND kind='test_deliverable' AND required=1 ORDER BY rowid", (str(issue_id),))
    reasons, checks = [], []
    if not rows:
        reasons.append('missing_test_deliverable')
    want_head = head_sha.strip().lower() if isinstance(head_sha, str) and head_sha.strip() else None
    for acc in rows:
        crit = _json_obj(acc.get('criteria'))
        metrics = _json_obj(acc.get('metrics_json'))
        crit_env = crit.get('env')
        min_rounds = _test_min_rounds(acc.get('criteria'), env)
        areasons = []
        if acc.get('status') == 'waived' and allow_waived:
            checks.append({'id': acc['id'], 'ok': True, 'waived': True, 'reasons': []})
            continue
        if acc.get('status') != 'passed':
            areasons.append(f"status_not_passed:{acc['id']}:{acc.get('status')}")
        m_head = str(metrics.get('head_sha') or '').strip().lower()
        if not re.fullmatch(r'[0-9a-f]{40}', m_head) or not metrics.get('env') or metrics.get('rounds') is None or metrics.get('failed') is None:
            areasons.append(f"invalid_metrics:{acc['id']}")
        if want_head is not None and m_head != want_head:
            areasons.append(f"head_sha_mismatch:{acc['id']}:{m_head or 'missing'}!={want_head}")
        try:
            m_rounds = int(metrics.get('rounds'))
        except (TypeError, ValueError):
            m_rounds = -1
        try:
            m_failed = int(metrics.get('failed'))
        except (TypeError, ValueError):
            m_failed = -1
        if m_failed != 0:
            areasons.append(f"failed_gt_zero:{acc['id']}:{m_failed}")
        if m_rounds < min_rounds:
            areasons.append(f"rounds_lt_min:{acc['id']}:{m_rounds}<{min_rounds}")
        m_env = str(metrics.get('env') or '')
        if crit_env and m_env != str(crit_env):
            areasons.append(f"env_mismatch:{acc['id']}:{m_env}!={crit_env}")
        if env and m_env and m_env != str(env):
            areasons.append(f"gate_env_mismatch:{acc['id']}:{m_env}!={env}")
        if m_env and m_env not in TEST_ENVS:
            areasons.append(f"invalid_env:{acc['id']}:{m_env}")
        checks.append({'id': acc['id'], 'ok': not areasons, 'status': acc.get('status'), 'reasons': areasons,
                       'min_rounds': min_rounds, 'rounds': m_rounds, 'failed': m_failed, 'head_sha': m_head, 'env': m_env})
        reasons.extend(areasons)
    return {'ok': bool(rows) and not reasons, 'issue_id': str(issue_id), 'head_sha': want_head,
            'reasons': reasons, 'acceptances': checks}


def review_submit(conn, *, run_id=None, dispatch_id=None, p0=None, p1=None, p2=None, blocking=None, summary=None, outcome=None, findings_file=None, redundant_dead_branch_only=None, affected_lines=None, verdict=None, bounce_to_test=False):
    now = now_iso()
    with tx(conn):
        run = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (str(run_id),)) if run_id else None
        if run is None and dispatch_id: run = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (str(dispatch_id),))
        if run is None: raise WorkLedgerError('run_not_found', run_id=run_id, dispatch_id=dispatch_id)
        if run.get('verdict') != 'running':
            raise WorkLedgerError(f"run_not_running: verdict={run.get('verdict')}", run_id=run['id'], verdict=run.get('verdict'))
        req_verdict = str(verdict).strip().lower() if verdict is not None else None
        if req_verdict not in (None, 'test_rejected'):
            raise WorkLedgerError(f"invalid verdict: {verdict!r}; only 'test_rejected' is supported")
        if req_verdict == 'test_rejected' or bounce_to_test:
            summary_txt = str(summary or '').strip()
            if not summary_txt: raise WorkLedgerError('summary is required for test_rejected bounce (--summary <缺何端到端测试>)')
            _ensure_worker_runs_verdict_check(conn)
            old_metrics = _review_metrics(run)
            bounce_metrics = dict(old_metrics)
            bounce_metrics.update({'bounce_to_test': True, 'verdict': 'test_rejected', 'summary': summary_txt, 'submitted_via': 'review-submit', 'bounced_at': now})
            fields = {'verdict': 'test_rejected', 'blocking': 1, 'finished_at': now, 'summary': summary_txt,
                      'metrics_json': json.dumps(bounce_metrics, ensure_ascii=False, sort_keys=True)}
            _update(conn, 'worker_runs', {'id': run['id']}, fields)
            issue_id = run.get('issue_id')
            if issue_id is None and run.get('ticket_id'):
                t = _one(conn, 'SELECT issue_id FROM tickets WHERE id=?', (run['ticket_id'],))
                issue_id = t['issue_id'] if t else None
            invalidated = []
            if issue_id is not None:
                run_head = str(run.get('head_sha') or '').strip().lower()
                for acc in _all(conn, "SELECT * FROM acceptances WHERE issue_id=? AND kind='test_deliverable' ORDER BY rowid", (str(issue_id),)):
                    m = _json_obj(acc.get('metrics_json'))
                    m_head = str(m.get('head_sha') or '').strip().lower()
                    if acc.get('status') == 'passed' or (run_head and m_head == run_head):
                        m2 = dict(m)
                        m2.update({'bounced_by_run_id': run['id'], 'bounce_reason': summary_txt, 'bounced_at': now})
                        _update(conn, 'acceptances', {'id': acc['id']}, {
                            'status': 'failed',
                            'metrics_json': json.dumps(m2, ensure_ascii=False, sort_keys=True),
                            'verified_at': None,
                            'updated_at': now})
                        invalidated.append(acc['id'])
            return {'ok': True, 'run_id': run['id'], 'dispatch_id': run.get('dispatch_id'), 'verdict': 'test_rejected',
                    'bounce_to_test': True, 'blocking': True, 'summary': summary_txt, 'issue_id': issue_id,
                    'invalidated_test_deliverables': invalidated}
        old_metrics = _review_metrics(run)
        if outcome is not None or findings_file is not None:
            if outcome not in ('succeeded', 'failed'):
                raise WorkLedgerError(f"invalid outcome: {outcome!r}; expected succeeded|failed")
            if not findings_file: raise WorkLedgerError('findings_file is required with --outcome')
            fpath = _abs(findings_file)
            if not os.path.isfile(fpath): raise WorkLedgerError(f'findings_file not found: {fpath}')
            data = open(fpath, 'rb').read()
            import hashlib
            digest = hashlib.sha256(data).hexdigest()
            verdict = 'ok' if outcome == 'succeeded' else 'error'
            metrics = dict(old_metrics)
            metrics.update({'mode': 'find_only', 'outcome': outcome, 'findings_file': fpath,
                            'findings_sha256': digest, 'findings_bytes': len(data),
                            'submitted_via': 'review-submit'})
            if summary is not None: metrics['summary'] = summary
            fields = {'verdict': verdict, 'finished_at': now, 'summary': summary if summary is not None else run.get('summary'),
                      'metrics_json': json.dumps(metrics, ensure_ascii=False, sort_keys=True)}
            _update(conn, 'worker_runs', {'id': run['id']}, fields)
            updated = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run['id'],))
            return {'ok': True, 'run_id': run['id'], 'dispatch_id': run.get('dispatch_id'), 'verdict': verdict,
                    'mode': 'find_only', 'outcome': outcome, 'findings_file': fpath, 'findings_sha256': digest,
                    'findings_bytes': len(data), 'acceptance_id': None, 'acceptance_status': None}
        for name, val in (('p0', p0), ('p1', p1), ('p2', p2)):
            if val is None or isinstance(val, bool):
                raise WorkLedgerError(f'{name} is required and must be an integer >= 0')
            _int_pos(name, val, 0)
        if blocking is None:
            raise WorkLedgerError('blocking is required (true|false)')
        if isinstance(blocking, str):
            if blocking.strip().lower() not in ('true', 'false', '1', '0', 'yes', 'no'):
                raise WorkLedgerError(f'invalid blocking: {blocking!r}')
            blocking = blocking.strip().lower() in ('true', '1', 'yes')
        p0, p1, p2, blocking = int(p0), int(p1), int(p2), bool(blocking)
        if blocking != (p0 > 0 or p1 > 0):
            raise WorkLedgerError(f'blocking_inconsistent: blocking={blocking} but p0={p0}, p1={p1} (must equal p0>0 or p1>0)')
        micro_metrics = {}
        if redundant_dead_branch_only is not None or affected_lines is not None:
            if redundant_dead_branch_only is None or affected_lines is None:
                raise WorkLedgerError('micro metrics require both --redundant-dead-branch-only and --affected-lines')
            if isinstance(redundant_dead_branch_only, bool):
                micro_only = redundant_dead_branch_only
            elif isinstance(redundant_dead_branch_only, str) and redundant_dead_branch_only.strip().lower() in ('true', 'false', '1', '0', 'yes', 'no'):
                micro_only = redundant_dead_branch_only.strip().lower() in ('true', '1', 'yes')
            else:
                raise WorkLedgerError(f'invalid redundant_dead_branch_only: {redundant_dead_branch_only!r}; expected true|false')
            if isinstance(affected_lines, bool) or not isinstance(affected_lines, int) or affected_lines < 0:
                raise WorkLedgerError(f'invalid affected_lines: {affected_lines!r}; expected integer >= 0')
            micro_metrics = {'redundant_dead_branch_only': micro_only, 'affected_lines': affected_lines}
        issue_id = run.get('issue_id')
        if issue_id is None and run.get('ticket_id'):
            t = _one(conn, 'SELECT issue_id FROM tickets WHERE id=?', (run['ticket_id'],))
            issue_id = t['issue_id'] if t else None
        binding = _review_binding_for_run(run, dispatch_id=run.get('dispatch_id') or run['id'], stage=run.get('stage') or '')
        existing_acc = _review_acceptance_find(conn, issue_id)
        if existing_acc is not None:
            cur_b = _review_binding_from_row(existing_acc)
            if cur_b is not None and not _review_binding_match(cur_b, binding):
                raise WorkLedgerError('review_binding_stale: acceptance binding does not match run binding', run_id=run['id'],
                                      current_binding=cur_b, target_binding=binding)
        passed = (not blocking and p0 == 0 and p1 == 0)
        verdict = 'ok' if passed else 'blocked'
        verdict_data = {'p0': p0, 'p1': p1, 'p2_count': p2, 'blocking': blocking,
                        'summary': summary if summary is not None else '', 'submitted_via': 'review-submit'}
        verdict_data.update(micro_metrics)
        metrics = dict(old_metrics); metrics.update(verdict_data)
        fields = {'verdict': verdict, 'p0': p0, 'p1': p1, 'p2_count': p2, 'blocking': 1 if blocking else 0,
                  'finished_at': now, 'summary': summary if summary is not None else run.get('summary'),
                  'metrics_json': json.dumps(metrics, ensure_ascii=False, sort_keys=True)}
        _update(conn, 'worker_runs', {'id': run['id']}, fields)
        aid = acc_status = None
        if issue_id is not None:
            aid, _ = _review_acceptance_upsert(conn, issue_id, binding=binding, status='passed' if passed else 'failed',
                                               verdict_data=verdict_data, event_kind='verdict', now=now)
            acc = _one(conn, 'SELECT * FROM acceptances WHERE id=?', (aid,)) if aid else None
            acc_status = acc['status'] if acc else None
        updated = _one(conn, 'SELECT * FROM worker_runs WHERE id=?', (run['id'],))
        return {'ok': True, 'run_id': run['id'], 'dispatch_id': run.get('dispatch_id'), 'verdict': verdict,
                'p0': p0, 'p1': p1, 'p2_count': p2, 'blocking': blocking, 'passed': passed,
                'acceptance_id': aid, 'acceptance_status': acc_status, 'binding': binding}


def _iso_epoch(val):
    if val is None: return time.time()
    if isinstance(val, (int, float)) and not isinstance(val, bool): return float(val)
    txt = str(val).strip()
    for fmt in ('%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            import calendar
            return float(calendar.timegm(time.strptime(txt[:19], fmt)))
        except ValueError:
            continue
    try:
        return float(txt)
    except ValueError:
        return time.time()


def _review_passed_row(row):
    if row.get('verdict') != 'ok': return False
    if row.get('p0') != 0 or row.get('p1') != 0: return False
    return row.get('blocking') == 0


def _micro_dead_metrics(row):
    m = _review_metrics(row)
    p0 = row.get('p0') if row.get('p0') is not None else m.get('p0')
    p1 = row.get('p1') if row.get('p1') is not None else m.get('p1')
    aff = m.get('affected_lines')
    return (p0 == 0 and isinstance(p1, int) and p1 > 0 and m.get('redundant_dead_branch_only') is True
            and isinstance(aff, int) and not isinstance(aff, bool) and aff < 20)


def review_round_status(conn, *, issue_id=None, head_sha=None, round_no=None, window_hours=24, now=None, activity='all'):
    now_s = _iso_epoch(now)
    window_s = float(window_hours) * 3600.0
    params = []
    where = ["review_level IS NOT NULL", "action IN ('A3','A4')"]
    if issue_id is not None:
        where.append('(issue_id=? OR ticket_id IN (SELECT id FROM tickets WHERE issue_id=?))')
        params.extend([str(issue_id), str(issue_id)])
    if head_sha:
        where.append('head_sha=?'); params.append(str(head_sha))
    rows_all = _all(conn, "SELECT * FROM worker_runs WHERE " + ' AND '.join(where) + ' ORDER BY started_at, id', params)
    raw_window_rows = []
    for r in rows_all:
        ts = _iso_epoch(r.get('started_at'))
        if now_s - ts < window_s:
            raw_window_rows.append(r)
    test_rejected_count = sum(1 for r in raw_window_rows if r.get('verdict') == 'test_rejected')
    test_rejected_total = sum(1 for r in rows_all if r.get('verdict') == 'test_rejected')
    rows = [r for r in rows_all if r.get('verdict') != 'test_rejected']
    window_rows = [r for r in raw_window_rows if r.get('verdict') != 'test_rejected']
    def rnum(r):
        val = r.get('review_round') if r.get('review_round') is not None else r.get('round_no')
        try: return int(val)
        except (TypeError, ValueError): return 0
    win_rounds = sorted({rnum(r) for r in window_rows if rnum(r) >= 1})
    target = int(round_no) if round_no is not None else None
    target_counted = bool(target is not None and target in win_rounds)
    cap = 3
    cap_exceeded = bool((target is not None and not target_counted and len(win_rounds) >= cap)
                        or (target is not None and target > cap and not target_counted)
                        or (target is None and len(win_rounds) >= cap))
    passed_rounds = sorted({rnum(r) for r in rows if _review_passed_row(r) and rnum(r) >= 1})
    last_round_passed = False
    prior_round = None
    if target is not None:
        prev_rows = [r for r in rows if 1 <= rnum(r) < target]
        if prev_rows:
            prior_round = max(rnum(r) for r in prev_rows)
            pl = [r for r in prev_rows if rnum(r) == prior_round]
            last_round_passed = any(_review_passed_row(r) for r in pl)
    else:
        if rows:
            last_round = max(rnum(r) for r in rows if rnum(r) >= 1) if any(rnum(r) >= 1 for r in rows) else None
            prior_round = last_round
            if last_round is not None:
                last_round_passed = any(_review_passed_row(r) for r in rows if rnum(r) == last_round)
    prior_passed = last_round_passed if target is not None else False
    micro_rounds = sorted({rnum(r) for r in rows if 1 <= rnum(r) and _micro_dead_metrics(r)})
    if target is not None:
        prev_micro = [n for n in micro_rounds if n < target][-2:]
    else:
        prev_micro = micro_rounds[-2:]
    consecutive_micro = len(prev_micro) >= 2
    compact = lambda r: {'run_id': r['id'], 'dispatch_id': r.get('dispatch_id'), 'action': r.get('action'),
                         'round': rnum(r), 'stage': r.get('stage'), 'review_level': r.get('review_level'),
                         'verdict': r.get('verdict'), 'p0': r.get('p0'), 'p1': r.get('p1'),
                         'p2_count': r.get('p2_count'), 'blocking': r.get('blocking'), 'head_sha': r.get('head_sha'),
                         'started_at': r.get('started_at'), 'finished_at': r.get('finished_at')}
    return {'issue_id': issue_id, 'head_sha': head_sha, 'now': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now_s)),
            'window_hours': window_hours, 'round_cap': cap, 'rows_total': len(rows),
            'test_rejected_count': test_rejected_count, 'test_rejected_total': test_rejected_total,
            'window_rows': [compact(r) for r in window_rows], 'window_rounds': win_rounds,
            'rounds_in_window': len(win_rounds), 'target_round': target, 'target_round_already_counted': target_counted,
            'round_cap_exceeded': cap_exceeded, 'passed_rounds': passed_rounds,
            'prior_round': prior_round, 'prior_passed': prior_passed, 'last_round_passed': last_round_passed,
            'micro_rounds': micro_rounds, 'consecutive_micro_rounds': consecutive_micro}


def review_dispatch_info(conn, dispatch_id):
    row = _one(conn, 'SELECT * FROM worker_runs WHERE dispatch_id=?', (str(dispatch_id),)) if dispatch_id else None
    if row is None:
        return {'found': False, 'dispatch_id': str(dispatch_id) if dispatch_id else None}
    rnd = row.get('review_round') if row.get('review_round') is not None else row.get('round_no')
    passed = _review_passed_row(row)
    metrics = _review_metrics(row)
    binding = metrics.get('review_binding') if isinstance(metrics.get('review_binding'), dict) else None
    acc_info = None
    if row.get('issue_id'):
        acc = _review_acceptance_find(conn, row['issue_id'])
        if acc is not None:
            cur_b = _review_binding_from_row(acc)
            acc_info = {'id': acc['id'], 'status': acc['status'], 'metrics': _review_metrics(acc),
                        'binding': cur_b, 'binding_matches': bool(cur_b and _review_binding_match(cur_b, {**binding, 'stage': row.get('stage') or ''} if binding else _review_binding_for_run(row)))}
    return {'found': True, 'dispatch_id': str(dispatch_id), 'run_id': row['id'], 'issue_id': row.get('issue_id'),
            'ticket_id': row.get('ticket_id'), 'action': row.get('action'), 'role': str(row.get('action') or '').lower(),
            'review_level': row.get('review_level'), 'round': int(rnd or 0), 'round_no': row.get('round_no'),
            'stage': row.get('stage'), 'head_sha': row.get('head_sha'), 'verdict': row.get('verdict'),
            'p0': row.get('p0'), 'p1': row.get('p1'), 'p2_count': row.get('p2_count'),
            'blocking': (bool(row.get('blocking')) if row.get('blocking') is not None else None),
            'passed': passed, 'started_at': row.get('started_at'), 'finished_at': row.get('finished_at'),
            'summary': row.get('summary'), 'metrics': metrics, 'acceptance': acc_info}


def review_runs_since(conn, since_iso=None, limit=200):
    if since_iso:
        rows = _all(conn, "SELECT * FROM worker_runs WHERE review_level IS NOT NULL AND started_at>=? ORDER BY started_at DESC LIMIT ?", (str(since_iso), int(limit)))
    else:
        rows = _all(conn, "SELECT * FROM worker_runs WHERE review_level IS NOT NULL ORDER BY started_at DESC LIMIT ?", (int(limit),))
    return [review_dispatch_info(conn, r.get('dispatch_id')) if r.get('dispatch_id') else {'found': False, 'run_id': r['id']} for r in rows]

# ---------- CLI ----------
def _add_common(parser, suppress=False):
    parser.add_argument('--db', default=argparse.SUPPRESS if suppress else None, help='work_ledger SQLite path override')
    parser.add_argument('--json', action='store_true', default=argparse.SUPPRESS if suppress else False)
    parser.add_argument('--audit-log', dest='audit_log', default=argparse.SUPPRESS if suppress else None, help='audit jsonl path override (or WORK_LEDGER_AUDIT_LOG)')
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
    global argparse
    import argparse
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
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, ('--project', 'project_id'), ('--milestone', 'milestone_id'), '--title', '--summary', '--status', '--remote-issue-ref', ('--owner-card-item-id', 'owner_card_item_id', int), ('--rehome-candidate', 'rehome_candidate', int), '--rehome-status', '--rehomed-to', '--rehomed-at'); _arg(q, '--reopen', action='store_true'); _arg(q, '--reason'); _add_null(q); q.set_defaults(fn=lambda a: _run(a, True, lambda c: issue_update(c, a.id, reopen=a.reopen, reason=a.reason, audit_log=a.audit_log, **_fields(a, ISSUE_UPD, ('milestone_id', 'remote_issue_ref', 'owner_card_item_id', 'rehome_status', 'rehomed_to', 'rehomed_at')))))
    q = ps.add_parser('close'); _add_common(q, True); q.add_argument('id'); _arg(q, '--status', choices=['done', 'canceled'], default='done'); _arg(q, '--force-waive', action='store_true'); _arg(q, '--reason'); _bind(q, True, issue_close, 'id', 'status', 'force_waive', 'reason', 'audit_log')
    p = sub.add_parser('dep'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', req=True, dest='depends_on_id'); _arg(q, '--kind', req=True, dest='dep_kind'); _arg(q, '--note', default=''); _bind(q, True, dep_add, 'issue_id', 'depends_on_id', 'dep_kind', 'note')
    q = ps.add_parser('remove'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', req=True, dest='depends_on_id'); _arg(q, '--kind', dest='dep_kind'); _bind(q, True, dep_remove, 'issue_id', 'depends_on_id', 'dep_kind')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--depends-on', '--depends-on-id', dest='depends_on_id'); _bind(q, False, dep_list, 'issue_id', 'depends_on_id')
    p = sub.add_parser('ticket'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('create'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--from-bot', '--from', req=True, dest='from_bot'); _arg(q, '--to-bot', '--to', req=True, dest='to_bot'); _arg(q, '--title', req=True); _arg(q, '--status', default='working'); _arg(q, '--wait-kind'); _arg(q, '--wait-until'); _arg(q, '--wait-reason'); _arg(q, '--expected-scope', default='medium'); _arg(q, '--orca-item-id', type=int); _arg(q, '--orca-chat-id'); _arg(q, '--session-scope'); _arg(q, '--request-id'); _arg(q, '--handoff-msg-id'); _arg(q, '--latest-note', default=''); _arg(q, '--id', dest='ticket_id'); _bind(q, True, ticket_create, 'issue_id', 'from_bot', 'to_bot', 'title', 'status', 'wait_kind', 'wait_until', 'wait_reason', 'expected_scope', 'orca_item_id', 'orca_chat_id', 'session_scope', 'request_id', 'handoff_msg_id', 'latest_note', 'ticket_id')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--status'); _arg(q, '--to-bot'); _arg(q, '--from-bot'); _bind(q, False, ticket_list, 'issue_id', 'status', 'to_bot', 'from_bot')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, '--from-bot', '--to-bot', '--title', '--status', '--wait-kind', '--wait-until', '--wait-reason', '--expected-scope', ('--orca-item-id', 'orca_item_id', int), '--orca-chat-id', '--session-scope', '--request-id', '--handoff-msg-id', '--latest-note'); _arg(q, '--reopen', action='store_true'); _arg(q, '--reason'); _add_null(q); q.set_defaults(fn=lambda a: _run(a, True, lambda c: ticket_update(c, a.id, reopen=a.reopen, reason=a.reason, audit_log=a.audit_log, **_fields(a, TICKET_UPD, ('wait_kind', 'wait_until', 'wait_reason', 'orca_item_id', 'orca_chat_id', 'session_scope', 'request_id', 'handoff_msg_id')))))
    q = ps.add_parser('close'); _add_common(q, True); q.add_argument('id'); _arg(q, '--latest-note'); _bind(q, True, ticket_close, 'id', 'latest_note')
    p = sub.add_parser('acceptance'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('add'); _add_common(q, True); _arg(q, '--kind', req=True); _arg(q, '--title', req=True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--milestone', '--milestone-id', dest='milestone_id'); _arg(q, '--criteria', default=''); _arg(q, '--status', default='pending'); _arg(q, '--required', default='1'); _arg(q, '--mr-repo'); _arg(q, '--mr-iid', type=int); _arg(q, '--baseline-a'); _arg(q, '--measured-b'); _arg(q, '--metrics-json'); _arg(q, '--evidence-ref'); _arg(q, '--due-at'); _arg(q, '--verified-at'); _arg(q, '--id', dest='acceptance_id'); _bind(q, True, acceptance_add, 'kind', 'title', 'issue_id', 'milestone_id', 'criteria', 'status', 'required', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'verified_at', 'acceptance_id')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--issue', '--issue-id', dest='issue_id'); _arg(q, '--milestone', '--milestone-id', dest='milestone_id'); _arg(q, '--status'); _arg(q, '--kind'); _bind(q, False, acceptance_list, 'issue_id', 'milestone_id', 'status', 'kind')
    q = ps.add_parser('update'); _add_common(q, True); q.add_argument('id'); _opts(q, ('--issue', 'issue_id'), ('--milestone', 'milestone_id'), '--kind', '--title', '--criteria', '--status', '--required', '--mr-repo', ('--mr-iid', 'mr_iid', int), '--baseline-a', '--measured-b', '--metrics-json', '--evidence-ref', '--due-at', '--verified-at'); _add_null(q); _bind(q, True, acceptance_update, 'id', fields=ACCEPTANCE_UPD, nullable=('issue_id', 'milestone_id', 'mr_repo', 'mr_iid', 'baseline_a', 'measured_b', 'metrics_json', 'evidence_ref', 'due_at', 'verified_at'))
    q = ps.add_parser('record-test'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--head', '--head-sha', req=True, dest='head_sha'); _arg(q, '--env', req=True); _arg(q, '--rounds', type=int, req=True); _arg(q, '--passed', type=int, req=True); _arg(q, '--failed', type=int, req=True); _arg(q, '--cmd', default=''); _arg(q, '--evidence', default=''); _arg(q, '--acceptance-id'); q.set_defaults(fn=lambda a: _run(a, True, lambda c: record_test_deliverable(c, issue_id=a.issue_id, head_sha=a.head_sha, env=a.env, rounds=a.rounds, passed=a.passed, failed=a.failed, cmd=a.cmd, evidence=a.evidence, acceptance_id=a.acceptance_id)))
    q = ps.add_parser('check-test'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--head', '--head-sha', dest='head_sha'); _arg(q, '--env'); q.set_defaults(fn=_cmd_acceptance_check_test)
    p = sub.add_parser('review-submit'); _add_common(p, True); _arg(p, '--run-id'); _arg(p, '--dispatch-id'); _arg(p, '--p0', type=int); _arg(p, '--p1', type=int); _arg(p, '--p2', type=int); _arg(p, '--blocking'); _arg(p, '--summary'); _arg(p, '--outcome'); _arg(p, '--findings-file'); _arg(p, '--redundant-dead-branch-only'); _arg(p, '--affected-lines', type=int); _arg(p, '--verdict'); _arg(p, '--bounce-to-test', action='store_true'); p.set_defaults(fn=lambda a: _run(a, True, lambda c: review_submit(c, run_id=a.run_id, dispatch_id=a.dispatch_id, p0=a.p0, p1=a.p1, p2=a.p2, blocking=a.blocking, summary=a.summary, outcome=a.outcome, findings_file=a.findings_file, redundant_dead_branch_only=a.redundant_dead_branch_only, affected_lines=a.affected_lines, verdict=a.verdict, bounce_to_test=a.bounce_to_test)))
    p = sub.add_parser('review_round_status'); _add_common(p, True); _arg(p, '--issue', '--issue-id', dest='issue_id'); _arg(p, '--head', '--head-sha', dest='head_sha'); _arg(p, '--round-no', '--round', type=int, dest='round_no'); _arg(p, '--window-hours', type=float, default=24.0); _arg(p, '--now'); p.set_defaults(fn=lambda a: _run(a, False, lambda c: review_round_status(c, issue_id=a.issue_id, head_sha=a.head_sha, round_no=a.round_no, window_hours=a.window_hours, now=a.now)))
    p = sub.add_parser('review_dispatch_info'); _add_common(p, True); _arg(p, '--dispatch-id', '--dispatch', req=True, dest='dispatch_id'); p.set_defaults(fn=lambda a: _run(a, False, lambda c: review_dispatch_info(c, a.dispatch_id)))
    p = sub.add_parser('mr'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('upsert'); _add_common(q, True); _arg(q, '--repo', req=True); _arg(q, '--iid', type=int, req=True); _opts(q, ('--head-sha', 'head_sha'), '--state', '--draft', '--author', ('--author-role', 'author_role'), '--title', ('--merge-status', 'merge_status'), '--approval', ('--ci-summary', 'ci_summary'), ('--unresolved-threads', 'unresolved_threads', int), ('--updated-at', 'updated_at'), ('--last-synced-at', 'last_synced_at'), ('--source-branch', 'source_branch'), ('--target-branch', 'target_branch'), '--reviewers', ('--merged-at', 'merged_at'), ('--files-changed', 'files_changed', int), ('--prod-added', 'prod_added', int), ('--prod-deleted', 'prod_deleted', int), ('--test-added', 'test_added', int), ('--test-deleted', 'test_deleted', int)); _add_null(q); q.set_defaults(fn=lambda a: _run(a, True, lambda c: mr_upsert(c, a.repo, a.iid, **_fields(a, MR_FIELDS, ('merged_at',)))))
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--repo'); _arg(q, '--iid', type=int); _arg(q, '--state'); _bind(q, False, mr_list, 'repo', 'iid', 'state')
    q = ps.add_parser('link'); _add_common(q, True); _arg(q, '--issue', '--issue-id', req=True, dest='issue_id'); _arg(q, '--repo', req=True, dest='mr_repo'); _arg(q, '--iid', type=int, req=True, dest='mr_iid'); _arg(q, '--relation', default='deliverable'); _arg(q, '--anchor-level', default='L2'); _arg(q, '--evidence', default=''); _bind(q, True, mr_link, 'issue_id', 'mr_repo', 'mr_iid', 'relation', 'anchor_level', 'evidence')
    p = sub.add_parser('run'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('start'); _add_common(q, True); _arg(q, '--ticket', '--ticket-id', req=True, dest='ticket_id'); _arg(q, '--bot-name', '--bot', req=True, dest='bot_name'); _arg(q, '--action', req=True); _arg(q, '--model', req=True); _arg(q, '--dispatch-id'); _arg(q, '--review-level'); _arg(q, '--effort'); _arg(q, '--round-no', type=int, default=1); _arg(q, '--verdict', default='running'); _arg(q, '--summary'); _arg(q, '--metrics-json'); _arg(q, '--id', dest='run_id'); _arg(q, '--started-at'); _bind(q, True, run_start, 'ticket_id', 'bot_name', 'action', 'model', 'dispatch_id', 'review_level', 'effort', 'round_no', 'verdict', 'summary', 'metrics_json', 'run_id', 'started_at')
    q = ps.add_parser('finish'); _add_common(q, True); q.add_argument('id'); _arg(q, '--verdict', req=True); _arg(q, '--summary'); _arg(q, '--metrics-json'); _arg(q, '--finished-at'); _bind(q, True, run_finish, 'id', 'verdict', 'summary', 'metrics_json', 'finished_at')
    q = ps.add_parser('list'); _add_common(q, True); _arg(q, '--ticket', '--ticket-id', dest='ticket_id'); _arg(q, '--bot-name'); _arg(q, '--verdict'); _bind(q, False, run_list, 'ticket_id', 'bot_name', 'verdict')
    p = sub.add_parser('cursor'); _add_common(p, True); ps = p.add_subparsers(dest='sub', required=True)
    q = ps.add_parser('set'); _add_common(q, True); _arg(q, '--entity-type', '--type', req=True, dest='entity_type'); _arg(q, '--entity-key', '--key', req=True, dest='entity_key'); _opts(q, ('--slot-key', 'slot_key'), ('--seen-hash', 'seen_hash'), ('--owner-ack-sha', 'owner_ack_sha'), ('--decided-note', 'decided_note')); _add_null(q); _bind(q, True, cursor_set, 'entity_type', 'entity_key', fields=CURSOR_UPD, nullable=('owner_ack_sha', 'decided_note'))
    q = ps.add_parser('get'); _add_common(q, True); _arg(q, '--entity-type', '--type', req=True, dest='entity_type'); _arg(q, '--entity-key', '--key', req=True, dest='entity_key'); _bind(q, False, cursor_get, 'entity_type', 'entity_key')
    q = sub.add_parser('migrate-dry-run'); _add_common(q, True); _arg(q, '--mr-ledger-db'); _arg(q, '--bot-items-db'); _arg(q, '--improvement-json'); _arg(q, '--bots-dir'); _arg(q, '--owner-author'); _arg(q, '--out'); _arg(q, '--json-out'); _arg(q, '--preview-json'); _arg(q, '--report-md'); q.set_defaults(fn=_cmd_migrate)
    q = sub.add_parser('migrate'); _add_common(q, True); _arg(q, '--apply', action='store_true'); _arg(q, '--mr-ledger-db'); _arg(q, '--bot-items-db'); _arg(q, '--improvement-json'); _arg(q, '--bots-dir'); _arg(q, '--owner-author'); _arg(q, '--out'); _arg(q, '--json-out'); _arg(q, '--preview-json'); _arg(q, '--report-md'); q.set_defaults(fn=_cmd_migrate)
    q = sub.add_parser('rehome'); _add_common(q, True); _arg(q, '--from', req=True, dest='from_misc'); _arg(q, '--to', req=True, dest='to_issue'); _arg(q, '--anchor-level', default='L1'); _arg(q, '--evidence', default=''); q.set_defaults(fn=_cmd_rehome)
    q = sub.add_parser('ingest-orca'); _add_common(q, True); _arg(q, '--quick', action='store_true'); _arg(q, '--bot-filter', action='append'); _arg(q, '--orchestration-db'); _arg(q, '--bot-items-db'); _arg(q, '--bots-dir'); q.set_defaults(fn=_cmd_ingest)
    return parser
def _cmd_acceptance_check_test(args):
    result = _run(args, False, lambda c: check_test_deliverable_gate(c, issue_id=args.issue_id, head_sha=args.head_sha, env=getattr(args, 'env', None)))
    _emit(args, result)
    return 0 if result.get('ok') else 2


def _cmd_migrate(args):
    if getattr(args, 'cmd', None) == 'migrate' and getattr(args, 'apply', False):
        result = migrate_apply(db_path=args.db, mr_ledger_db=args.mr_ledger_db, bot_items_db=args.bot_items_db, improvement_json=args.improvement_json, bots_dir=args.bots_dir, owner_author=args.owner_author, preview_json=args.preview_json, report_md=args.report_md, audit_log=args.audit_log)
        print(json.dumps(result, ensure_ascii=False, indent=2 if getattr(args, 'json', False) else None)); return 0
    out = getattr(args, 'report_md', None) or getattr(args, 'out', None) or DEFAULT_PREVIEW_OUT
    jout = getattr(args, 'preview_json', None) or getattr(args, 'json_out', None)
    result = migrate_dry_run(mr_ledger_db=args.mr_ledger_db, bot_items_db=args.bot_items_db, improvement_json=args.improvement_json, bots_dir=args.bots_dir, owner_author=args.owner_author, out=out, json_out=jout)
    if getattr(args, 'json', False): print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"preview: {result['outputs']['markdown']}")
        if result['outputs'].get('json'): print(f"json: {result['outputs']['json']}")
    return 0
def _cmd_rehome(args):
    def run(conn):
        res = rehome_misc(conn, args.from_misc, args.to_issue, anchor_level=args.anchor_level, evidence=args.evidence, audit_log=args.audit_log)
        return res
    result = _run(args, True, run)
    print(json.dumps(result, ensure_ascii=False, indent=2 if getattr(args, 'json', False) else None)); return 0
def _cmd_ingest(args):
    bf = []
    for item in (args.bot_filter or []):
        bf.extend(x.strip() for x in item.split(',') if x.strip())
    result = ingest_orca(quick=args.quick, bot_filter=bf, orchestration_db=args.orchestration_db, bot_items_db=args.bot_items_db, bots_dir=args.bots_dir, db_path=args.db, audit_log=getattr(args, 'audit_log', None))
    print(json.dumps(result, ensure_ascii=False, indent=2 if getattr(args, 'json', False) else None)); return 0

def _parse_ingest_fast(argv):
    quick = False; json_flag = False; db = orcdb = botdb = botsdir = audit_log = None; bf = []
    i = 0
    while i < len(argv):
        t = argv[i]
        if t == 'ingest-orca': i += 1; continue
        if t == '--quick': quick = True; i += 1; continue
        if t == '--json': json_flag = True; i += 1; continue
        key = t; val = None
        if '=' in t and t.startswith('--'): key, val = t.split('=', 1)
        if key not in ('--db', '--bot-filter', '--orchestration-db', '--bot-items-db', '--bots-dir', '--audit-log'): return None
        if val is None:
            if i + 1 >= len(argv): return None
            val = argv[i + 1]; i += 2
        else: i += 1
        if key == '--db': db = val
        elif key == '--orchestration-db': orcdb = val
        elif key == '--bot-items-db': botdb = val
        elif key == '--bots-dir': botsdir = val
        elif key == '--audit-log': audit_log = val
        else: bf.extend(x.strip() for x in val.split(',') if x.strip())
    return {'json': json_flag, 'kwargs': {'quick': quick, 'bot_filter': bf or None, 'orchestration_db': orcdb, 'bot_items_db': botdb, 'bots_dir': botsdir, 'db_path': db, 'audit_log': audit_log}}
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    json_flag = '--json' in argv
    try:
        if 'ingest-orca' in argv:
            fast = _parse_ingest_fast(argv)
            if fast is not None:
                json_flag = fast['json']
                result = ingest_orca(**fast['kwargs'])
                if not (fast['kwargs'].get('quick') and os.environ.get('ORCA_WORK_LEDGER_SILENT') == '1'):
                    print(json.dumps(result, ensure_ascii=False, indent=2 if json_flag else None))
                return 0
        args = _build_cli().parse_args(argv)
        json_flag = getattr(args, 'json', False)
        result = args.fn(args)
        if isinstance(result, int): return result
        if getattr(args, 'cmd', None) not in ('migrate-dry-run', 'migrate', 'rehome', 'ingest-orca'): _emit(args, result)
        return 0
    except AcceptanceGateError as exc:
        if json_flag: print(json.dumps(exc.payload(), ensure_ascii=False, indent=2))
        else:
            print(f'ERROR: {exc}', file=sys.stderr)
            for acc in exc.details.get('unpassed_acceptances', []): print(json.dumps(acc, ensure_ascii=False), file=sys.stderr)
        return 2
    except (WorkLedgerError, sqlite3.Error, OSError, ValueError) as exc:
        payload = exc.payload() if isinstance(exc, WorkLedgerError) else {'error': str(exc), 'error_type': type(exc).__name__}
        if json_flag: print(json.dumps(payload, ensure_ascii=False, indent=2))
        else: print(f'ERROR: {exc}', file=sys.stderr)
        return 2

if __name__ == '__main__':
    sys.exit(main())
