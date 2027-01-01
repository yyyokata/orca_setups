#!/usr/bin/env python3
import sys; _T0 = __import__('time').monotonic(); _CHILD = "import binascii,marshal,os,sys,types\ncache,script=sys.argv[1],sys.argv[2]\ndef load(n,s,c):\n st=os.stat(s)\n try:\n  b=open(c,'rb').read();ok=len(b)>=16 and int.from_bytes(b[4:8],'little')==0 and int.from_bytes(b[8:12],'little')==int(st.st_mtime) and int.from_bytes(b[12:16],'little')==st.st_size\n except Exception:ok=False\n if not ok:\n  import py_compile;os.makedirs(os.path.dirname(c),exist_ok=True);py_compile.compile(s,cfile=c,doraise=True);b=open(c,'rb').read()\n co=marshal.loads(b[16:]);m=types.ModuleType(n);m.__file__=s;m.__package__=n.rpartition('.')[0];sys.modules[n]=m;exec(co,m.__dict__);return m\ndef key(p):return format(binascii.crc32(p.encode())&0xffffffff,'08x')+'-'+(sys.implementation.cache_tag or '')\nps=os.path.join(os.path.dirname(script),'common','protocols.py')\ntry:\n if os.path.isfile(ps):\n  pm=load('common.protocols',ps,os.path.join(cache,key(ps)+'.pyc'));cm=types.ModuleType('common');cm.__path__=[os.path.dirname(ps)];cm.__package__='common';cm.protocols=pm;sys.modules.setdefault('common',cm)\nexcept Exception:pass\ntry:m=load('work_ledger',script,os.path.join(cache,key(script)+'.pyc'))\nexcept Exception:\n m=types.ModuleType('work_ledger');m.__file__=script;m.__package__='';sys.modules['work_ledger']=m;exec(compile(open(script,encoding='utf-8').read(),script,'exec'),m.__dict__)\nraise SystemExit(m.main(sys.argv[3:]))"
def _tel(action, status, reason='', **kw):
    try:
        os = __import__('os'); e = os.environ; p = e.get('OPS_TELEMETRY_PATH') or ''
        if e.get('ORCA_TELEMETRY_DISABLE') not in (None, '', '0', 'false', 'False') or (not p and (any(e.get(k) for k in ('PYTEST_CURRENT_TEST', 'UNITTEST', 'ORCA_TEST_MODE')) or any(m in sys.modules for m in ('pytest', 'unittest')))): return
        p = p or os.path.join(os.path.expanduser('~'), '.orca', 'state', 'ops_telemetry.jsonl'); s = (lambda v: '"' + str(v).replace('\\', '\\\\').replace('"', '\\"') + '"'); d = {'ts': (lambda x: x[:-2] + ':' + x[-2:])(__import__('time').strftime('%Y-%m-%dT%H:%M:%S%z')), 'component': 'post_bash_ledger', 'action': action, 'status': status, 'reason': reason, 'duration_ms': int((__import__('time').monotonic() - _T0) * 1000)}; d.update(kw); os.makedirs(os.path.dirname(p) or '.', exist_ok=True); open(p, 'a', encoding='utf-8').write('{' + ','.join(s(k) + ':' + (('true' if v else 'false') if isinstance(v, bool) else (str(v) if isinstance(v, int) else s(v))) for k, v in d.items()) + '}\n')
    except Exception: pass
def _ctx():
    try: os = __import__('os'); d = (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip(); s = (os.environ.get('ORCA_WORK_LEDGER_SCRIPT') or '').strip(); a = (os.environ.get('WORK_LEDGER_AUDIT_LOG') or '').strip(); r = '' if d and s and a else ((os.environ.get('ORCA_ROOT') or '').strip() or (__import__('json').load(open(os.path.expanduser('~/.orca/local-profile.json'), encoding='utf-8')).get('orca_root') or '').strip())
    except Exception: os = __import__('os'); d = (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip(); s = (os.environ.get('ORCA_WORK_LEDGER_SCRIPT') or '').strip(); a = (os.environ.get('WORK_LEDGER_AUDIT_LOG') or '').strip(); r = (os.environ.get('ORCA_ROOT') or '').strip()
    r = os.path.abspath(os.path.expanduser(r)) if r else os.path.abspath(os.path.expanduser('~/.orca')); db = os.path.abspath(os.path.expanduser(d)) if d else os.path.join(r, 'state', 'work_ledger.sqlite'); audit = os.path.abspath(os.path.expanduser(a)) if a else os.path.join(os.path.dirname(db), 'work_ledger_audit.jsonl'); c = os.path.join(r, 'bots', 'shared-rules', 'work_ledger.py'); return (r, os.path.abspath(os.path.expanduser(d)), s, os.path.abspath(os.path.expanduser(a))) if d and s and a else (r, db, s or (c if os.path.isfile(c) else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'shared-rules', 'work_ledger.py')), audit)
def _body(s, M='(\n[ "$__pbg_e" = 1 ] && builtin set -e\nif [ "$__pbg_ok" = 1 ]; then exec >"$__pbg_log" 2>&1; fi\n', S='\n); __pbg_rc=$?; __pbg_done=1; ', T='if [ -n "$__pbg_old_exit" ]; then builtin eval "$__pbg_old_exit"; else builtin trap - EXIT; fi; '): i = s.find(M); k = s.find('\n', i + len(M)) if i >= 0 else -1; e = s.rfind(S); pre = s[i + len(M):k] if k >= 0 else ''; return s[k + 1:e] if (pre == ':' or (pre.startswith('builtin trap ') and pre.endswith(' EXIT'))) and e >= k + 1 and s[e + len(S):].startswith(T) else None
def _resp_ok(o, r, t): return not (o.get('is_interrupt') is True or o.get('is_error') is True or o.get('error') not in (None, '', False) or t.get('run_in_background') not in (None, False, '', 'false', 'False')) and (isinstance(r, str) or (isinstance(r, dict) and r.get('is_error') is not True and r.get('exit_code') in (None, 0) and r.get('interrupted') in (None, False) and not r.get('backgroundTaskId') and not r.get('backgroundOutputPath') and r.get('timedOutAfterMs') is None))
def _hit(t, p=True):
    for i, x in enumerate(t):
        if p and (x == 'env' or ('=' in x and x.split('=', 1)[0].isidentifier())): continue
        if p and (x.rsplit('/', 1)[-1] == 'orca' or (x in ('$ORCA_CLI_COMMAND', '${ORCA_CLI_COMMAND}', '${ORCA_CLI_COMMAND:-orca}') and ((__import__('os').environ.get('ORCA_CLI_COMMAND') or ('orca' if ':-' in x else '')).rsplit('/', 1)[-1] == 'orca'))) and (t[i+1:i+2] == ['orchestration'] or t[i+1:i+3] == ['bot', 'item']): return True
        p = x in (';', '&&', '||') or x.endswith(';')
    return False
def main():
    try:
        if 'orca' not in (raw := sys.stdin.read()) and 'ORCA_CLI_COMMAND' not in raw and '\\u' not in raw and raw.lstrip().startswith('{') and raw.rstrip().endswith('}'): return
        try: import os; obj = __import__('json').loads(raw)
        except Exception: _tel('hook', 'error', 'invalid_json'); return
        if not isinstance(obj, dict) or obj.get('tool_name') != 'Bash' or not isinstance(ti := obj.get('tool_input'), dict) or not _resp_ok(obj, obj.get('tool_response'), ti): return
        if not isinstance(cmd := ti.get('command'), str) or (s := cmd.lstrip()).startswith('#') or ('orca' not in s and 'ORCA_CLI_COMMAND' not in s): return
        if s.startswith('__pbg_log='):
            if (s := _body(s)) is None: _tel('hook', 'error', 'wrapper_unparsed'); return
            if (s := s.lstrip()).startswith('#') or ('orca' not in s and 'ORCA_CLI_COMMAND' not in s): return
        try: lx = __import__('shlex').shlex(s, posix=True); lx.whitespace_split = True; toks = list(lx)
        except Exception: _tel('hook', 'error', 'shlex_error'); return
        if not _hit(toks): return
        if (os.environ.get('ORCA_WORK_LEDGER_DISABLE') or '').strip().lower() in ('1', 'true', 'yes', 'on'): _tel('hook', 'skip', 'disabled'); return
        root, db, script, audit = _ctx(); import fcntl, select
        if (os.environ.get('ORCA_TEST_MODE') or '').strip().lower() in ('1', 'true', 'yes', 'on') and not (os.environ.get('ORCA_WORK_LEDGER_DB') or '').strip() and not (os.environ.get('ORCA_ROOT') or '').strip(): _tel('hook', 'skip', 'test_mode_no_db'); return
        try: lf = open(db + '.ingest.lock', 'a+'); fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: _tel('hook', 'skip', 'lock_busy'); return
        except Exception as exc: _tel('hook', 'error', 'lock_open_failed', error=type(exc).__name__); return
        env = dict(os.environ, ORCA_WORK_LEDGER_LOCK_HELD='1', WORK_LEDGER_AUDIT_LOG=audit, ORCA_WORK_LEDGER_SILENT='1', PYTHONDONTWRITEBYTECODE='1'); cache = os.path.join(os.path.dirname(db), '.work_ledger_pyc'); cmdline = [sys.executable, '-I', '-B', '-S', '-c', _CHILD, cache, script, 'ingest-orca', '--quick', '--db', db, '--audit-log', audit]; dn = os.open('/dev/null', os.O_RDWR)
        try: pid = os.posix_spawn(cmdline[0], cmdline, env, file_actions=[(os.POSIX_SPAWN_DUP2, dn, 0), (os.POSIX_SPAWN_DUP2, dn, 1), (os.POSIX_SPAWN_DUP2, dn, 2)])
        finally: os.close(dn)
        try: fd = os.pidfd_open(pid, 0); select.select([fd], [], [], 1.85)[0] or (_ for _ in ()).throw(TimeoutError); _, status = os.waitpid(pid, 0); rc = os.waitstatus_to_exitcode(status); os.close(fd)
        except Exception:
            for f in (lambda: os.kill(pid, 9), lambda: os.waitpid(pid, 0)):
                with __import__('contextlib').suppress(Exception): f()
            _tel('hook', 'error', 'timeout'); return
        _tel('hook', 'hit', 'ingested' if rc == 0 else 'ingest_nonzero', rc=rc)
    except BaseException as exc: _tel('hook', 'error', 'unhandled', error=type(exc).__name__)
main()
