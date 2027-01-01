#!/usr/bin/env python3
import sys; _CHILD = "import binascii,marshal,os,sys,types\ncache,script=sys.argv[1],sys.argv[2]\ndef load(n,s,c):\n st=os.stat(s)\n try:\n  b=open(c,'rb').read();ok=len(b)>=16 and int.from_bytes(b[4:8],'little')==0 and int.from_bytes(b[8:12],'little')==int(st.st_mtime) and int.from_bytes(b[12:16],'little')==st.st_size\n except Exception:ok=False\n if not ok:\n  import py_compile;os.makedirs(os.path.dirname(c),exist_ok=True);py_compile.compile(s,cfile=c,doraise=True);b=open(c,'rb').read()\n co=marshal.loads(b[16:]);m=types.ModuleType(n);m.__file__=s;m.__package__=n.rpartition('.')[0];sys.modules[n]=m;exec(co,m.__dict__);return m\ndef key(p):return format(binascii.crc32(p.encode())&0xffffffff,'08x')+'-'+(sys.implementation.cache_tag or '')\nps=os.path.join(os.path.dirname(script),'common','protocols.py')\ntry:\n if os.path.isfile(ps):\n  pm=load('common.protocols',ps,os.path.join(cache,key(ps)+'.pyc'));cm=types.ModuleType('common');cm.__path__=[os.path.dirname(ps)];cm.__package__='common';cm.protocols=pm;sys.modules.setdefault('common',cm)\nexcept Exception:pass\ntry:m=load('work_ledger',script,os.path.join(cache,key(script)+'.pyc'))\nexcept Exception:\n m=types.ModuleType('work_ledger');m.__file__=script;m.__package__='';sys.modules['work_ledger']=m;exec(compile(open(script,encoding='utf-8').read(),script,'exec'),m.__dict__)\nraise SystemExit(m.main(sys.argv[3:]))"
def _tel(action, status, reason='', **kw):
    try:
        if __import__('os').environ.get('ORCA_TELEMETRY_DISABLE') not in (None, '', '0', 'false', 'False') or not (p := __import__('os').environ.get('OPS_TELEMETRY_PATH')): return
        os = __import__('os'); s = (lambda v: '"' + str(v).replace('\\', '\\\\').replace('"', '\\"') + '"'); d = {'ts': (lambda x: x[:-2] + ':' + x[-2:])(__import__('time').strftime('%Y-%m-%dT%H:%M:%S%z')), 'component': 'post_bash_ledger', 'action': action, 'status': status, 'reason': reason}; d.update(kw); os.makedirs(os.path.dirname(p) or '.', exist_ok=True); open(p, 'a', encoding='utf-8').write('{' + ','.join(s(k) + ':' + (('true' if v else 'false') if isinstance(v, bool) else (str(v) if isinstance(v, int) else s(v))) for k, v in d.items()) + '}\n')
    except Exception: pass
def _ctx():
    os = __import__('os'); d = (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip(); s = (os.environ.get('ORCA_WORK_LEDGER_SCRIPT') or '').strip(); a = (os.environ.get('WORK_LEDGER_AUDIT_LOG') or '').strip()
    if d and s and a: return '', os.path.abspath(os.path.expanduser(d)), s, os.path.abspath(os.path.expanduser(a))
    try: r = (os.environ.get('ORCA_ROOT') or '').strip() or (__import__('json').load(open(os.path.expanduser('~/.orca/local-profile.json'), encoding='utf-8')).get('orca_root') or '').strip()
    except Exception: r = (os.environ.get('ORCA_ROOT') or '').strip()
    r = os.path.abspath(os.path.expanduser(r)) if r else os.path.abspath(os.path.expanduser('~/.orca')); db = os.path.abspath(os.path.expanduser(d)) if d else os.path.join(r, 'state', 'work_ledger.sqlite'); audit = os.path.abspath(os.path.expanduser(a)) if a else os.path.join(os.path.dirname(db), 'work_ledger_audit.jsonl'); c = os.path.join(r, 'bots', 'shared-rules', 'work_ledger.py'); return r, db, s or (c if os.path.isfile(c) else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'shared-rules', 'work_ledger.py')), audit
def _quoted_ok(s):
    q=None;i=0
    while i<len(s):
        c=s[i];i+=1;q=None if q and c==q else (q or (c if c in ('"',"'") or (c=='\\' and i>=len(s)) else None));i+=i<len(s) and c=='\\' and (q is None or q=='"')
    return not q
def main():
    try:
        raw = sys.stdin.read()
        if 'orca' not in raw and '\\u' not in raw and raw.lstrip().startswith('{') and raw.rstrip().endswith('}'): return
        try: import os, _json; scan = _json.make_scanner(type('C', (), {'strict': True, 'object_hook': None, 'object_pairs_hook': None, 'parse_float': float, 'parse_int': int, 'parse_constant': lambda *a: None, 'memo': {}, 'parse_string': _json.scanstring, 'parse_object': None, 'parse_array': None})())
        except Exception: scan = None
        try: obj = scan(raw, 0)[0] if scan else __import__('json').loads(raw)
        except Exception: _tel('hook', 'error', 'invalid_json'); return
        if (not isinstance(obj, dict) or obj.get('tool_name') != 'Bash' or not isinstance((resp := obj.get('tool_response')), dict) or resp.get('is_error') is True or (resp.get('exit_code') not in (None, 0)) or not isinstance((cmd := (obj.get('tool_input') or {}).get('command') if isinstance(obj.get('tool_input'), dict) else None), str) or 'orca' not in cmd or cmd.lstrip().startswith('#')): return
        try: toks = [t.strip('"\'') for t in cmd.split()[:3]] if _quoted_ok(cmd) else (_ for _ in ()).throw(ValueError('quote'))
        except Exception: _tel('hook', 'error', 'shlex_error'); return
        if not toks or toks[0].rsplit('/', 1)[-1] != 'orca' or not (len(toks) >= 2 and (toks[1] == 'orchestration' or (toks[1] == 'bot' and len(toks) >= 3 and toks[2] == 'item'))): return
        if (os.environ.get('ORCA_WORK_LEDGER_DISABLE') or '').strip().lower() in ('1', 'true', 'yes', 'on'): _tel('hook', 'skip', 'disabled'); return
        root, db, script, audit = _ctx(); import fcntl, select
        if (os.environ.get('ORCA_TEST_MODE') or '').strip().lower() in ('1', 'true', 'yes', 'on') and not (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip() and not (os.environ.get('ORCA_ROOT') or '').strip(): _tel('hook', 'skip', 'test_mode_no_db'); return
        try: lf = open(db + '.ingest.lock', 'a+')
        except Exception as exc: _tel('hook', 'error', 'lock_open_failed', error=type(exc).__name__); return
        try: fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: _tel('hook', 'skip', 'lock_busy'); return
        env = dict(os.environ, ORCA_WORK_LEDGER_LOCK_HELD='1', WORK_LEDGER_AUDIT_LOG=audit, ORCA_WORK_LEDGER_SILENT='1', PYTHONDONTWRITEBYTECODE='1'); cache = os.path.join(os.path.dirname(db), '.work_ledger_pyc'); cmdline = [sys.executable, '-I', '-B', '-S', '-c', _CHILD, cache, script, 'ingest-orca', '--quick', '--db', db, '--audit-log', audit]; dn = os.open('/dev/null', os.O_RDWR)
        try: pid = os.posix_spawn(cmdline[0], cmdline, env, file_actions=[(os.POSIX_SPAWN_DUP2, dn, 0), (os.POSIX_SPAWN_DUP2, dn, 1), (os.POSIX_SPAWN_DUP2, dn, 2)])
        finally: os.close(dn)
        try:
            fd = os.pidfd_open(pid, 0); select.select([fd], [], [], 1.85)[0] or (_ for _ in ()).throw(TimeoutError); _, status = os.waitpid(pid, 0); rc = os.waitstatus_to_exitcode(status); os.close(fd)
        except Exception:
            for f in (lambda: os.kill(pid, 9), lambda: os.waitpid(pid, 0)):
                try: f()
                except Exception: pass
            _tel('hook', 'error', 'timeout'); return
        _tel('hook', 'hit', 'ingested' if rc == 0 else 'ingest_nonzero', rc=rc)
    except BaseException as exc: _tel('hook', 'error', 'unhandled', error=type(exc).__name__)
main()
