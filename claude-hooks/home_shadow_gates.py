#!/usr/bin/env python3
"""Item 460 SHADOW rules; never changes allow/deny, fail-open.

Item 487 planner/broadcast/guard contracts live in _pre_bash_core.py. This
module is intentionally small (~200 lines) and only observes SHADOW hits;
shell AST analysis is lazily imported from _shell_ast.py when needed.
"""
import json, os, re, shlex, sys, time
RULE_BARE_BOT_TO = "bare_bot_to_shadow"
RULE_DUP_REPLY_MSGID = "dup_reply_msgid_shadow"
RULE_DIRECT_PROD_EDIT = "direct_prod_edit_shadow"
DUP_WINDOW = 600.0
MAX_STATE = 128
DEFAULT_STATE = "~/.orca/state/home_shadow_state.json"
STATE_ENV = "ORCA_HOME_SHADOW_STATE"
_BARE = frozenset({"bot:Planner", "bot:Utility", "bot:Utility"})
_BOOL = frozenset({"--json", "--full", "--help", "-h"})
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIR_RE = re.compile(r"^\d*(&>>|&>|>>|>\||<>|<<<|<<|>&|<&|>|<)(.*)$")
_WRITE_REDIR = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_WRITE_ANY = frozenset({"mv", "tee", "truncate", "touch", "rm", "unlink", "shred", "chmod", "chown", "chgrp"})
_WRITE_LAST = frozenset({"cp", "install", "rsync", "ln"})
_PY = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_SEP = set(";&|()\n")


def _shell_ast_mod():
    try:
        import _shell_ast as _sa
        return _sa
    except Exception:
        return None


def _home(): return os.path.normpath(os.environ.get("HOME") or os.path.expanduser("~"))
def _protected(tok, home):
    raw = str(tok or "").strip().strip("'\"")
    if raw == "~": raw = home
    elif raw.startswith("~/"): raw = os.path.join(home, raw[2:])
    else: raw = raw.replace("${HOME}", home).replace("$HOME", home)
    norm = os.path.normpath(raw)
    rel = norm[len(home) + 1:] if norm.startswith(home + "/") else ""
    if not rel:
        m = re.match(r"^/(?:home/[^/]+|Users/[^/]+|root)/(.+)$", norm)
        rel = m.group(1) if m else ""
    for prefix in (".claude/hooks/", ".orca/bots/bot-4/scripts/"):
        if rel.startswith(prefix):
            name = rel[len(prefix):]
            return len(name) > 3 and "/" not in name and name.endswith(".py")
    return False
def _default_segments(text):
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|\n()")
        lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
        toks = list(lex)
    except Exception:
        return []
    segs, cur = [], []
    for tok in toks:
        if tok and set(tok) <= _SEP:
            if cur: segs.append(cur); cur = []
        else: cur.append(tok)
    if cur: segs.append(cur)
    return segs
def _cmd_tokens(seg, exec_tokens):
    ex = list(exec_tokens(seg) if exec_tokens else seg)
    i = 0
    while i < len(ex) and (os.path.basename(ex[i]) == "env" or _ASSIGN.match(ex[i])): i += 1
    return ex[i:]
def _hsg_flags(args, names):
    found = {n: [] for n in names}; i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("--help", "-h"): i += 1; continue
        if tok == "--": break
        if tok in _BOOL: i += 1; continue
        if tok.startswith("--"):
            if "=" in tok: name, val = tok.split("=", 1); i += 1
            else: name, val = tok, (args[i + 1] if i + 1 < len(args) else ""); i += 2
            if name in found: found[name].append(val)
            continue
        if tok.startswith("-") and tok != "-": i += 1; continue
        break
    return found
def _bare(args):
    if "--help" in args or "-h" in args: return None
    f = _hsg_flags(args, ("--to", "--chat", "--item"))
    if f["--chat"] or f["--item"]: return None
    hit = next((str(v).strip() for v in f["--to"] if str(v).strip() in _BARE), None)
    return f"to={hit} missing --chat/--item" if hit else None
def _redirs(tokens, home):
    clean, hit, i = [], None, 0
    while i < len(tokens):
        m = _REDIR_RE.match(tokens[i])
        if not m: clean.append(tokens[i]); i += 1; continue
        op, target = m.groups(); i += 1
        if not target and i < len(tokens) and not _REDIR_RE.match(tokens[i]):
            target = tokens[i]; i += 1
        if hit is None and op in _WRITE_REDIR and _protected(target, home):
            hit = f"redirect {op} {os.path.basename(os.path.normpath(target))}"
    return clean, hit
def _direct(seg, ex, home):
    _, hit = _redirs(seg, home)
    if hit: return hit
    if not ex: return None
    head = os.path.basename(ex[0])
    if head == "deploy_script.py" or (_PY.match(head) and any(os.path.basename(a) == "deploy_script.py" for a in ex[1:])):
        return None
    args, _ = _redirs(ex[1:], home)
    if not args: return None
    if head in _WRITE_LAST:
        ops = [t for t in args if not (t.startswith("-") and t != "-")]
        if ops and _protected(ops[-1], home): return f"{head} -> {ops[-1]}"
        return None
    if head in _WRITE_ANY:
        hit = next((t for t in args if _protected(t, home)), None)
        return f"{head} -> {hit}" if hit else None
    if head == "dd":
        hit = next((t[3:] for t in args if t.startswith("of=") and _protected(t[3:], home)), None)
        return f"dd of={hit}" if hit else None
    if head in ("sed", "perl") and any(
        t == "--in-place" or t.startswith("-i") or (head == "perl" and t.startswith("-pi")) for t in args
    ):
        hit = next((t for t in args if _protected(t, home)), None)
        if hit: return f"{head} -i -> {hit}"
    return None
def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as fh: data = json.load(fh)
        raw = data.get("replies") if isinstance(data, dict) else None
        return {s: {m: float(ts) for m, ts in e.items() if isinstance(m, str)}
                for s, e in raw.items() if isinstance(s, str) and isinstance(e, dict)} if isinstance(raw, dict) else {}
    except Exception:
        return {}
def _save(path, replies):
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "replies": replies}, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        try: os.unlink(tmp)
        except Exception: pass
def _record(path, sid, ids, now):
    replies = _load(path)
    for key in list(replies):
        entries = replies[key]
        for mid in list(entries):
            if now - entries[mid] >= DUP_WINDOW: del entries[mid]
        if not entries: replies.pop(key, None)
    entries = replies.setdefault(sid, {})
    dups = [mid for mid in ids if mid in entries and 0 <= now - entries[mid] < DUP_WINDOW]
    for mid in ids: entries[mid] = now
    flat = sorted(((ts, key, mid) for key, items in replies.items() for mid, ts in items.items()), reverse=True)
    if len(flat) > MAX_STATE:
        replies = {}
        for ts, key, mid in flat[:MAX_STATE]: replies.setdefault(key, {})[mid] = ts
    _save(path, replies)
    return dups
def _emit(rule, sid, detail, tel, stream):
    clean = " ".join(str(detail or "").split())[:160]
    if tel is not None:
        try: tel("shadow_hit", 0, 0, rule=rule, mode="SHADOW", would_block=True, session_id=sid, detail=clean)
        except Exception: pass
    try:
        (stream if stream is not None else sys.stderr).write(
            f"[home-shadow] rule={rule} mode=SHADOW would_block=true session_id={sid or '-'} detail={clean}\n")
    except Exception: pass
def observe(cmd, payload=None, sid="", *, tel=None, owner_override=None, strip_heredocs=None,
            exec_tokens=None, lex_segments=None, now=None, state_path=None, stream=None):
    """Observe one Bash command; return hit rule names. Never raises or blocks."""
    hits = []
    try:
        if not isinstance(cmd, str) or not cmd: return hits
        if os.environ.get("ORCA_OWNER_OVERRIDE") == "1": return hits
        if "orchestration" not in cmd and ".claude/hooks/" not in cmd and ".orca/bots/bot-4/scripts/" not in cmd:
            return hits
        if owner_override is not None:
            try:
                if owner_override(cmd): return hits
            except Exception: pass
        elif "ORCA_OWNER_OVERRIDE" in cmd:
            ast = _shell_ast_mod()
            if ast is not None:
                try:
                    if ast.owner_override_cmd(cmd): return hits
                except Exception: pass
        session_id = sid
        if not session_id and isinstance(payload, dict): session_id = str(payload.get("session_id") or "")
        if not session_id: session_id = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "")
        home, now_ts = _home(), (float(now) if now is not None else time.time())
        reply_ids = []
        if "orchestration" in cmd:
            ast = _shell_ast_mod()
            invs = []
            if ast is not None:
                try: invs = ast.orca_invocations(cmd)
                except Exception: invs = []
            for group, sub, args in invs:
                if group != "orchestration":
                    continue
                if sub == "send":
                    detail = _bare(args)
                    if detail:
                        hits.append(RULE_BARE_BOT_TO); _emit(RULE_BARE_BOT_TO, session_id, detail, tel, stream)
                elif sub == "reply":
                    mid = next((str(v).strip() for v in _hsg_flags(args, ("--id",))["--id"] if str(v).strip()), "")
                    if mid: reply_ids.append(mid)
        if ".claude/hooks/" in cmd or ".orca/bots/bot-4/scripts/" in cmd:
            text = strip_heredocs(cmd) if strip_heredocs else cmd
            segs = (lex_segments(text) or []) if lex_segments else _default_segments(text)
            for seg in segs:
                if not seg: continue
                ex = _cmd_tokens(seg, exec_tokens)
                detail = _direct(seg, ex, home)
                if detail:
                    hits.append(RULE_DIRECT_PROD_EDIT); _emit(RULE_DIRECT_PROD_EDIT, session_id, detail, tel, stream)
        if reply_ids:
            path = state_path or os.environ.get(STATE_ENV) or os.path.expanduser(DEFAULT_STATE)
            for mid in _record(path, session_id, reply_ids, now_ts):
                hits.append(RULE_DUP_REPLY_MSGID)
                _emit(RULE_DUP_REPLY_MSGID, session_id, f"msg_id={mid} repeat within 600s", tel, stream)
    except Exception:
        return hits
    return hits
