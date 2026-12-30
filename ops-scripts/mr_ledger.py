#!/usr/bin/env python3
"""Lightweight shared SQLite incremental ledger for open MRs and active Orca items (stdlib)."""
from __future__ import annotations
import argparse, concurrent.futures as cf, contextlib, datetime as dt, fcntl, glob, json, os, re, sqlite3, subprocess, sys, time
from pathlib import Path
def _jload(p: str) -> dict:
    try: return d if isinstance((d := json.loads(Path(p).read_text(encoding="utf-8"))), dict) else {}
    except Exception: return {}
_PROF = _jload(os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json"))
_CFG, ORCA_ROOT = (_PROF.get("mr_ledger") if isinstance(_PROF.get("mr_ledger"), dict) else {}), (os.environ.get("ORCA_ROOT") or str(_PROF.get("orca_root") or os.path.expanduser("~/.orca")))
DEFAULT_DB, DEFAULT_ITEMS_DB, DEFAULT_SHADOW = (os.environ.get("ORCA_MR_LEDGER_DB") or os.path.join(ORCA_ROOT, "state", "mr_item_ledger.sqlite")), os.path.join(ORCA_ROOT, "bot-items.sqlite"), os.path.join(ORCA_ROOT, "state", "mr_ledger_shadow.jsonl")
COMPARE_FIELDS = ("head_sha", "state", "draft", "author", "title", "merge_status", "approval", "ci_summary", "unresolved_threads")
MR_COLS = ("repo", "iid", *COMPARE_FIELDS, "updated_at")
SCHEMA = "CREATE TABLE IF NOT EXISTS mrs(repo TEXT NOT NULL,iid INTEGER NOT NULL,head_sha TEXT DEFAULT '',state TEXT DEFAULT 'open',draft INTEGER DEFAULT 0,author TEXT DEFAULT '',title TEXT DEFAULT '',merge_status TEXT DEFAULT '',approval TEXT DEFAULT '',ci_summary TEXT DEFAULT '',unresolved_threads INTEGER DEFAULT 0,updated_at TEXT DEFAULT '',last_synced_at INTEGER DEFAULT 0,workstream TEXT DEFAULT '',owner_ack_sha TEXT DEFAULT '',decided_note TEXT DEFAULT '',PRIMARY KEY(repo,iid));CREATE TABLE IF NOT EXISTS item_meta(item_id INTEGER PRIMARY KEY,bot TEXT DEFAULT '',status TEXT DEFAULT '',workstream TEXT DEFAULT '',linked_mrs TEXT DEFAULT '[]',updated_at INTEGER DEFAULT 0,decided_note TEXT DEFAULT '',decided_shas TEXT DEFAULT '{}',wait_kind TEXT DEFAULT '',wait_until TEXT DEFAULT '',wait_ts INTEGER DEFAULT 0,wait_shas TEXT DEFAULT '{}');"
_ITEM_NEW_COLS = (("decided_shas", "TEXT DEFAULT '{}'"), ("wait_kind", "TEXT DEFAULT ''"), ("wait_until", "TEXT DEFAULT ''"), ("wait_ts", "INTEGER DEFAULT 0"), ("wait_shas", "TEXT DEFAULT '{}'"))
UPSERT_MR = f"INSERT INTO mrs({','.join(MR_COLS)},last_synced_at,workstream) VALUES({','.join('?'*14)}) ON CONFLICT(repo,iid) DO UPDATE SET " + ",".join(f"{c}=excluded.{c}" for c in MR_COLS[2:] + ("last_synced_at", "workstream"))
UPSERT_ITEM = "INSERT INTO item_meta(item_id,bot,status,workstream,linked_mrs,updated_at,wait_kind,wait_until,wait_ts,wait_shas) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET bot=excluded.bot,status=excluded.status,workstream=excluded.workstream,linked_mrs=excluded.linked_mrs,updated_at=excluded.updated_at,wait_kind=excluded.wait_kind,wait_until=excluded.wait_until,wait_ts=excluded.wait_ts,wait_shas=excluded.wait_shas"
def _ensure_item_cols(con: sqlite3.Connection) -> None:
    have = {r[1] for r in con.execute("PRAGMA table_info(item_meta)")}
    changed = False
    for col, decl in _ITEM_NEW_COLS:
        if col not in have:
            con.execute(f"ALTER TABLE item_meta ADD COLUMN {col} {decl}"); changed = True
    if changed: con.commit()
def _open_db(path: str, ro: bool = False) -> sqlite3.Connection:
    if not ro: os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    con = sqlite3.connect(f"file:{path}?mode=ro" if ro else path, uri=ro, timeout=5.0)
    if not ro:
        with contextlib.suppress(OSError): os.chmod(path, 0o600)
        con.executescript("PRAGMA journal_mode=WAL;" + SCHEMA)
        _ensure_item_cols(con)
    con.execute("PRAGMA busy_timeout=5000"); con.row_factory = sqlite3.Row; return con
def _ts(v: str | None) -> float:
    try: t = dt.datetime.fromisoformat(str(v or "").strip().replace("Z", "+00:00")); return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp()
    except Exception: return 0.0
_WAIT_TAG_RE = re.compile(r"\[wait:([A-Za-z0-9_-]+)(?:\|([^\]]*))?\]")
_URL_MR_RE = re.compile(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:merge_requests|pull)/(\d+)")
_REF_MR_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)\s*[!#](\d+(?:\s*[,/]\s*[!#]?\d+)*)")
_BARE_MR_RE = re.compile(r"(?<![A-Za-z0-9_.-])!(\d+)(?!\d)")
def parse_wait_tag(note: str) -> dict:
    m = _WAIT_TAG_RE.search(note or "")
    if not m: return {"kind": "", "until": "", "mr": "", "reason": "", "kvs": {}}
    kvs = {}
    for part in (m.group(2) or "").split("|"):
        if "=" in part:
            k, _, v = part.partition("="); kvs[k.strip()] = v.strip()
    return {"kind": m.group(1), "until": kvs.get("until", ""), "mr": kvs.get("mr", ""), "reason": kvs.get("reason", ""), "kvs": kvs}
def _repo_cfg_map() -> dict[str, dict]:
    return {str(r["repo"]).strip(): r for r in (_CFG.get("repos") or []) if isinstance(r, dict) and str(r.get("repo") or "").strip()}
def _cfg_list(v) -> list[str]:
    if isinstance(v, str): v = [v]
    return [str(x).strip().lower() for x in (v if isinstance(v, (list, tuple, set)) else []) if str(x).strip()]
def _repo_terms(rp: str, c: dict) -> list[str]:
    names = [rp.lower(), rp.split("/")[-1].lower()]
    for k in ("aliases", "keywords"):
        names.extend(_cfg_list(c.get(k)))
    for k in ("code", "workstream"):
        v = str(c.get(k) or "").strip().lower()
        if v: names.append(v)
    return list(dict.fromkeys(n for n in names if n))
def _repo_alias_map(repo_list: list[str], extra_aliases: dict[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}; cfg = _repo_cfg_map()
    for rp in repo_list or []:
        rp = str(rp or "").strip()
        if not rp: continue
        for a in _repo_terms(rp, cfg.get(rp) or {}): out.setdefault(a, rp)
    if isinstance(extra_aliases, dict):
        for a, rp in extra_aliases.items():
            a_s, rp_s = str(a or "").strip().lower(), str(rp or "").strip()
            if a_s and rp_s: out.setdefault(a_s, rp_s)
    return out
def _kw_repos(text: str, repo_list: list[str]) -> set[str]:
    kw, out, cfg = (text or "").lower(), set(), _repo_cfg_map()
    for rp in repo_list or []:
        rp = str(rp or "").strip()
        if not rp: continue
        c = cfg.get(rp) or {}
        kws = [rp.lower(), rp.split("/")[-1].lower()] + _cfg_list(c.get("keywords"))
        tight = [k for k in _cfg_list(c.get("aliases")) + [str(c.get("workstream") or "").strip().lower()] if len(k) >= 4]
        if any(k and k in kw for k in kws) or any(k and re.search(rf"(?<![a-z0-9_]){re.escape(k)}(?![a-z0-9_])", kw) for k in tight): out.add(rp)
    return out
def _explicit_repos(text: str, aliases: dict[str, str]) -> set[str]:
    out: set[str] = set()
    for rp, _ in _URL_MR_RE.findall(text or ""):
        c = aliases.get(rp.strip().lower(), "")
        if c: out.add(c)
    for m in _REF_MR_RE.finditer(_URL_MR_RE.sub(" ", text or "")):
        c = aliases.get(m.group(1).strip().lower(), "")
        if c: out.add(c)
    return out
def _extract_mrs(primary: str, context: str, repo_list: list[str], unique_open_iids: dict[int, str] | None, extra_aliases: dict[str, str] | None) -> list[str]:
    aliases, repos, uoi, text = _repo_alias_map(repo_list, extra_aliases), list(repo_list or []), (unique_open_iids or {}), (primary or "")
    found: set[str] = set(); explicit_repos: set[str] = set()
    for rp, num in _URL_MR_RE.findall(text):
        c = aliases.get(rp.strip().lower(), "")
        if c: found.add(f"{c}#{num}"); explicit_repos.add(c)
    blob2 = _URL_MR_RE.sub(" ", text)
    for m in _REF_MR_RE.finditer(blob2):
        c = aliases.get(m.group(1).strip().lower(), "")
        if not c: continue
        explicit_repos.add(c)
        for n in re.findall(r"\d+", m.group(2)): found.add(f"{c}#{n}")
    blob3 = _REF_MR_RE.sub(lambda m: " " if aliases.get(m.group(1).strip().lower()) else m.group(0), blob2)
    ctx_explicit = _explicit_repos(context, aliases)
    explicit_repo = next(iter(explicit_repos)) if len(explicit_repos) == 1 else ("" if explicit_repos else (next(iter(ctx_explicit)) if len(ctx_explicit) == 1 else ""))
    kw_repos = _kw_repos(f"{context or ''} {text}", repos)
    kw_repo = next(iter(kw_repos)) if len(kw_repos) == 1 else ""
    for num_s in _BARE_MR_RE.findall(blob3):
        iid = int(num_s)
        if explicit_repo: rp = explicit_repo
        elif kw_repo: rp = kw_repo
        else: rp = uoi.get(iid) or uoi.get(str(iid), "")
        if rp: found.add(f"{rp}#{iid}")
    return sorted(found)
def extract_item_mrs(title: str, refs: str, wait_note: str, repo_list: list[str], unique_open_iids: dict[int, str] | None = None, extra_aliases: dict[str, str] | None = None) -> list[str]:
    blob = " ".join(x for x in (title or "", refs or "", wait_note or "") if x)
    return _extract_mrs(blob, blob, repo_list, unique_open_iids, extra_aliases)
def extract_wait_target_mrs(title: str, refs: str, wait_note: str, repo_list: list[str], unique_open_iids: dict[int, str] | None = None, extra_aliases: dict[str, str] | None = None) -> list[str]:
    tag = parse_wait_tag(wait_note or ""); context = " ".join(x for x in (title or "", refs or "") if x)
    scoped = str(tag.get("mr") or "").strip()
    if scoped: return _extract_mrs(scoped, context, repo_list, unique_open_iids, extra_aliases)
    outer = _WAIT_TAG_RE.sub(" ", wait_note or "")
    blob = " ".join(x for x in (context, outer.strip()) if x)
    return _extract_mrs(blob, blob, repo_list, unique_open_iids, extra_aliases)
def _parse_shas(v) -> dict:
    if isinstance(v, dict): return v
    try:
        d = json.loads(v or "{}"); return d if isinstance(d, dict) else {}
    except Exception: return {}
def _parse_iso_local(val: str, tz_h: int) -> dt.datetime | None:
    s = str(val or "").strip()
    if not s: return None
    try: t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception: return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone(dt.timedelta(hours=tz_h)))
def _check_wait_until(wu: str, now_ms: int, tz_offset_h: int = 8) -> tuple[bool, str]:
    s = str(wu or "").strip()
    if not s: return True, ""
    ud = _parse_iso_local(s, tz_offset_h)
    if ud is None: return False, ""
    tz = dt.timezone(dt.timedelta(hours=tz_offset_h)); ud_l = ud.astimezone(tz)
    now_l = dt.datetime.fromtimestamp(now_ms / 1000.0, tz)
    if any(c in s for c in ("T", " ", ":")):
        if now_ms > int(ud.timestamp() * 1000): return False, ""
        label = ud_l.strftime("%H:%M") if ud_l.date() == now_l.date() else ud_l.strftime("%m-%d %H:%M")
    else:
        if now_l.date() > ud_l.date(): return False, ""
        label = ud_l.strftime("%m-%d")
    return True, label
def resolve_deferred_mr(mr_row: dict, items_by_mr: dict[str, list[dict]], now_ms: int, tz_offset_h: int = 8, allow_external_approval: bool = True) -> dict | None:
    if not isinstance(mr_row, dict): return None
    acked = bool(mr_row.get("acked"))
    if not acked:
        oa, hs = str(mr_row.get("owner_ack_sha") or "").strip(), str(mr_row.get("head_sha") or "").strip()
        acked = bool(oa and hs and oa == hs)
    if acked: return {"kind": "acked", "label": "已表态"}
    repo, iid = str(mr_row.get("repo") or ""), mr_row.get("num", mr_row.get("iid"))
    if not repo or iid is None: return None
    key, head_sha, upd_ms = f"{repo}#{iid}", str(mr_row.get("head_sha") or "").strip(), mr_row.get("updated_ms")
    for it in (items_by_mr.get(key) or []):
        if not isinstance(it, dict) or str(it.get("status") or "") != "waiting": continue
        wk, wu, dn = str(it.get("wait_kind") or ""), str(it.get("wait_until") or ""), str(it.get("decided_note") or "").strip()
        kind, ulabel = "", ""
        if wk == "owner-deferred":
            ok, ulabel = _check_wait_until(wu, now_ms, tz_offset_h)
            if ok: kind = "owner-deferred"
        elif wk == "external-approval":
            if allow_external_approval:
                ok, ulabel = _check_wait_until(wu, now_ms, tz_offset_h)
                if ok: kind = "external-approval"
        elif dn:
            kind = "decided"
        if not kind: continue
        dshas = _parse_shas(it.get("decided_shas")) if kind == "decided" else {}
        if kind == "decided" and dshas:
            if not head_sha or str(dshas.get(key) or "").strip() != head_sha: continue
        else:
            shas = _parse_shas(it.get("wait_shas")); snap_sha = str(shas.get(key) or "").strip()
            if snap_sha:
                if not head_sha or head_sha != snap_sha: continue
            else:
                wait_ts = int(it.get("wait_ts") or 0)
                if not (wait_ts > 0 and upd_ms is not None and int(upd_ms) > 0 and int(upd_ms) <= wait_ts): continue
        item_id = it.get("item_id")
        if kind == "owner-deferred":
            label = f"#{item_id}暂缓至{ulabel}" if ulabel else f"#{item_id}暂缓"
        elif kind == "external-approval":
            label = f"#{item_id}外批至{ulabel}" if ulabel else f"#{item_id}外批"
        else:
            label = f"#{item_id}已决"
        return {"kind": kind, "item_id": item_id, "label": label}
    return None
def _uname(x) -> str:
    if isinstance(x, str): return x.split("@", 1)[0].strip()
    u = x.get("user") if isinstance(x, dict) and isinstance(x.get("user"), dict) else {}
    return next((v.split("@", 1)[0].strip() for v in ((x.get("username"), x.get("login"), x.get("user_name"), u.get("username")) if isinstance(x, dict) else ()) if isinstance(v, str) and v.strip()), "")
def _ws(repo: str, text: str, default: str = "") -> str:
    hay = f"{repo} {text}".lower(); return next((str(n) for n, kws in (_CFG.get("workstream_rules") or []) if any(str(k).lower() in hay for k in kws)), default or (repo.split("/")[-1] if repo else "other"))
def _specs(cli_repos: list[str] | None) -> list[dict]:
    cfg = [r for r in (_CFG.get("repos") or []) if isinstance(r, dict) and r.get("repo")]; return cfg if not cli_repos else [{r["repo"]: r for r in cfg}.get(rp, {"repo": rp, "author": None, "workstream": ""}) for rp in cli_repos]
def _run_data(cmd: list[str], timeout: float = 25.0) -> tuple[dict | None, str | None]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0: return None, f"rc={p.returncode}:{(p.stderr or p.stdout).strip()[:80]}"
        d = json.loads(p.stdout); data = d.get("data") if isinstance(d, dict) and d.get("status") == "success" else None
        return (data, None) if isinstance(data, dict) else (None, "bad response")
    except Exception as e: return None, f"{type(e).__name__}:{e}"
def _fetch_list(repo: str, author: str | None) -> tuple[list[dict], bool, str | None]:
    if not (tmpl := _CFG.get("list_cmd") or []): return [], False, "mr_ledger.list_cmd not configured"
    data, err = _run_data([str(t).format(repo=repo) for t in tmpl] + ([str(_CFG.get("author_flag") or "--author"), author] if author else []), 20.0)
    arr = data.get("merge_requests") if data else None
    if err or not isinstance(arr, list): return [], False, err or "missing merge_requests"
    out = [{"repo": repo, "iid": m["Number"], "state": str(m.get("Status") or "open").lower(), "draft": int(bool(m.get("Draft"))), "title": " ".join(str(m.get("Title") or "").split()), "updated_at": str(m.get("UpdatedAt") or m.get("CreatedAt") or ""), "created_at": str(m.get("CreatedAt") or ""), "head_sha": str(m.get("SourceCommitId") or "")} for m in arr if isinstance(m, dict) and isinstance(m.get("Number"), int)]
    return out, len(arr) >= int(data.get("total_count") or len(arr)), None
def _fetch_status(repo: str, iid: int, base: dict | None = None, ws: str = "") -> tuple[dict | None, str | None]:
    if not (tmpl := _CFG.get("status_cmd") or []): return None, "mr_ledger.status_cmd not configured"
    data, err = _run_data([str(t).format(repo=repo, iid=iid) for t in tmpl], 25.0)
    if err or not data: return None, err or "empty status"
    mrd, mg, rv, ck, th = (data.get(k) or {} for k in ("merge_request", "mergeability", "review", "check_runs", "threads"))
    b, fc = base or {}, (mg.get("failed_checks") or []); title = " ".join(str(mrd.get("title") or b.get("title") or "").split())
    mstat = "conflict" if ("checkNoConflict" in fc or mg.get("reason") == "conflict") else ("mergeable" if mg.get("mergeable") else str(mg.get("reason") or "blocked"))
    appr = ",".join(sorted({u for u in (_uname(x) for x in (rv.get("approved_by") or [])) if u}))
    rn, fl, csum = int(ck.get("running_count") or 0), int(ck.get("failed_count") or 0), str(ck.get("summary") or "unknown")
    ci = f"running/failed({fl})" if rn and fl else ("running" if rn else (f"some_failed({fl})" if fl else csum))
    return {"repo": repo, "iid": iid, "head_sha": str(mrd.get("source_commit_id") or b.get("head_sha") or ""), "state": str(mrd.get("status") or b.get("state") or "open").lower(), "draft": int(bool(mrd.get("draft", b.get("draft", 0)))), "author": _uname(mrd.get("created_by")) or str(b.get("author") or ""), "title": title, "merge_status": mstat, "approval": appr, "ci_summary": ci, "unresolved_threads": int(th.get("unresolved_count") or 0), "updated_at": str(b.get("updated_at") or mrd.get("updated_at") or ""), "workstream": _ws(repo, f"{title} {mrd.get('source_branch') or ''}", ws)}, None
def _fetch_batch(specs: list[dict], select_fn, on_status=None):
    calls, errors, listed, results, queue = 0, [], set(), [], []
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        lfuts = {ex.submit(_fetch_list, s["repo"], s.get("author")): s for s in specs}
        for fut in cf.as_completed(lfuts):
            s, calls = lfuts[fut], calls + 1; items, complete, err = fut.result()
            if err: errors.append(f"list {s['repo']}: {err}"); continue
            if complete: listed.add(s["repo"])
            queue.extend(select_fn(s, items, complete))
        sfuts = {ex.submit(_fetch_status, rp, iid, b, ws): (rp, iid, g) for rp, iid, b, ws, g in queue}
        for fut in cf.as_completed(sfuts):
            (rp, iid, g), calls = sfuts[fut], calls + 1; rec, err = fut.result()
            if on_status: on_status(rp, iid, g, rec, err)
            else: results.append((rp, iid, g, rec, err))
    return calls, results, errors, listed
def _sync_items(con: sqlite3.Connection, items_db: str) -> int:
    if not items_db or not os.path.exists(items_db): return 0
    _ensure_item_cols(con)
    names = {str(d["id"]): str(d["name"]) for p in glob.glob(os.path.join(ORCA_ROOT, "bots", "*", "bot.json")) for d in [_jload(p)] if d.get("id") and d.get("name")}
    repo_list = [s["repo"] for s in _specs(None)]
    open_rows = [dict(r) for r in con.execute("SELECT repo,iid,head_sha,updated_at FROM mrs WHERE state='open'")]
    open_mrs = {f"{r['repo']}#{r['iid']}": r for r in open_rows}
    iid_repos: dict[int, set[str]] = {}
    for r in open_rows:
        if r["repo"] in repo_list: iid_repos.setdefault(int(r["iid"]), set()).add(r["repo"])
    unique_open_iids = {iid: next(iter(s)) for iid, s in iid_repos.items() if len(s) == 1}
    prev_meta = {int(r["item_id"]): dict(r) for r in con.execute("SELECT item_id,wait_kind,wait_ts,wait_shas,decided_note FROM item_meta")}
    with contextlib.closing(sqlite3.connect(f"file:{items_db}?mode=ro", uri=True, timeout=5.0)) as src:
        src.row_factory = sqlite3.Row
        rows = list(src.execute("SELECT i.number,i.owner_bot_id,i.status,i.title,i.updated_at,e.data AS wait_data,e.created_at AS wait_created_at,GROUP_CONCAT(l.ref,' ') AS refs FROM items i LEFT JOIN item_events e ON e.id=i.wait_event LEFT JOIN item_links l ON l.item_uid=i.uid AND l.kind IN ('pr','url') GROUP BY i.uid"))
    for r in rows:
        item_id, status = int(r["number"]), str(r["status"])
        try: wd = json.loads(r["wait_data"] or "{}")
        except Exception: wd = {}
        wait_note = str(wd.get("note") or "") if isinstance(wd, dict) else ""
        wait_ts, tag = int(r["wait_created_at"] or 0), parse_wait_tag(wait_note)
        wait_kind, wait_until = tag["kind"], tag["until"]
        linked = extract_item_mrs(r["title"] or "", r["refs"] or "", "", repo_list, unique_open_iids)
        mrs = extract_wait_target_mrs(r["title"] or "", r["refs"] or "", wait_note, repo_list, unique_open_iids)
        pm = prev_meta.get(item_id) or {}; decided = str(pm.get("decided_note") or "").strip()
        if status == "waiting" and (wait_kind in ("owner-deferred", "external-approval") or decided):
            same_period = str(pm.get("wait_kind") or "") == wait_kind and int(pm.get("wait_ts") or 0) == wait_ts
            prev_shas = _parse_shas(pm.get("wait_shas")) if same_period else {}
            shas = {k: str(v) for k, v in prev_shas.items() if k in mrs and str(v or "").strip()}
            for key in mrs:
                if key in shas: continue
                mr = open_mrs.get(key)
                if not mr: continue
                head_sha, upd_ms = str(mr.get("head_sha") or "").strip(), int(_ts(mr.get("updated_at")) * 1000)
                if head_sha and wait_ts > 0 and upd_ms > 0 and upd_ms <= wait_ts: shas[key] = head_sha
            wait_vals = (wait_kind, wait_until, wait_ts, json.dumps(shas, ensure_ascii=False, sort_keys=True))
        else:
            wait_vals = ("", "", 0, "{}")
        blob = f"{r['title'] or ''} {r['refs'] or ''}"
        con.execute(UPSERT_ITEM, (item_id, names.get(str(r["owner_bot_id"]), str(r["owner_bot_id"])[:6]), status, _ws("", blob), json.dumps(linked, ensure_ascii=False), int(r["updated_at"] or 0), *wait_vals))
    return len(rows)
def _needs_refresh(row, it: dict, now: int, full: bool, ttl: int, rttl: int, adays: int, attl: int) -> tuple[bool, bool]:
    if full or row is None or int(row["last_synced_at"] or 0) <= 0 or row["state"] != "open": return True, False
    if it["updated_at"] != (row["updated_at"] or "") or it["draft"] != int(row["draft"] or 0) or it["title"] != (row["title"] or "") or (it["head_sha"] and it["head_sha"] != (row["head_sha"] or "")): return True, False
    elapsed, ci = now - int(row["last_synced_at"] or 0), (row["ci_summary"] or "").lower()
    if "running" in ci or "pending" in ci: return elapsed >= rttl, False
    ref_ts = _ts(it["updated_at"] or it["created_at"])
    if ref_ts > 0 and (now - ref_ts) / 86400.0 > adays: return elapsed >= attl, elapsed < attl
    return elapsed >= (ttl + (int(it["iid"]) * 37) % min(600, ttl) if ttl > 0 else 0), False
def sync_ledger(db_path: str = DEFAULT_DB, *, items_db: str = DEFAULT_ITEMS_DB, repos: list[str] | None = None, full: bool = False, ttl: int = 3600, running_ttl: int = 300, ancient_days: int = 30, ancient_ttl: int = 86400) -> dict:
    t0, now, specs = time.monotonic(), int(time.time()), _specs(repos)
    if not specs: return {"ok": False, "errors": ["no repos configured"]}
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    with open(f"{db_path}.lock", "a+", encoding="utf-8") as lfp:
        try: fcntl.flock(lfp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return {"ok": True, "skipped_lock": True, "reason": "lock_held"}
        try:
            with contextlib.closing(_open_db(db_path)) as con:
                existing, st, errors, items_n = {(r["repo"], int(r["iid"])): dict(r) for r in con.execute("SELECT * FROM mrs")}, {"open": 0, "skipped": 0, "anc": 0, "ref": 0, "arc": 0}, [], 0
                def _sel(s, items, complete):
                    jobs, iids = [], set()
                    for it in items:
                        iids.add(it["iid"]); st["open"] += 1; need, anc = _needs_refresh(existing.get((s["repo"], it["iid"])), it, now, full, ttl, running_ttl, ancient_days, ancient_ttl)
                        if need: jobs.append((s["repo"], it["iid"], it, s.get("workstream") or "", False))
                        else: st["skipped"] += 1; st["anc"] += int(anc)
                    return jobs + ([(rp, iid, r, s.get("workstream") or "", True) for (rp, iid), r in existing.items() if rp == s["repo"] and r["state"] == "open" and iid not in iids] if complete else [])
                def _commit(rp, iid, is_gone, rec, err):
                    if (err or not rec) and is_gone:
                        with con: con.execute("UPDATE mrs SET state='archived',last_synced_at=? WHERE repo=? AND iid=?", (now, rp, iid)); st["arc"] += 1
                    elif err or not rec: errors.append(f"status {rp}#{iid}: {err}")
                    else:
                        if is_gone and rec["state"] == "open": rec["state"] = "archived"
                        with con: con.execute(UPSERT_MR, tuple(rec[c] for c in MR_COLS) + (int(time.time()), rec["workstream"])); st["arc" if is_gone else "ref"] += 1
                calls, _, fetch_errs, _ = _fetch_batch(specs, _sel, on_status=_commit); errors = fetch_errs + errors
                try:
                    with con: items_n = _sync_items(con, items_db)
                except Exception as e: errors.append(f"items_sync:{type(e).__name__}:{e}")
                return {"ok": not errors, "mode": "full" if full else "incremental", "wall_s": round(time.monotonic() - t0, 2), "calls": calls, "open_mrs": st["open"], "refreshed": st["ref"], "skipped": st["skipped"], "ancient_skipped": st["anc"], "archived": st["arc"], "items_synced": items_n, "errors": errors}
        finally: fcntl.flock(lfp.fileno(), fcntl.LOCK_UN)
def shadow_compare(db_path: str = DEFAULT_DB, *, shadow_log: str = DEFAULT_SHADOW, **kw) -> dict:
    inc = sync_ledger(db_path, full=False, **kw)
    if inc.get("skipped_lock") or inc.get("calls", 0) == 0: return inc
    with contextlib.closing(_open_db(db_path, ro=True)) as con: ledger = {(r["repo"], int(r["iid"])): dict(r) for r in con.execute("SELECT * FROM mrs WHERE state='open'")}
    t0 = time.monotonic(); full_calls, results, live_errs, listed = _fetch_batch(_specs(kw.get("repos")), lambda s, items, _: [(s["repo"], it["iid"], it, s.get("workstream") or "", False) for it in items])
    full_wall, live = round(time.monotonic() - t0, 2), {}
    for rp, iid, _, rec, err in results:
        if rec and not err: live[(rp, iid)] = rec
        else: live_errs.append(f"status {rp}#{iid}: {err}")
    extra = [k for k in sorted(set(ledger) - set(live)) if k[0] in listed]
    mm_list = [{"mr": f"{k[0]}#{k[1]}", "field": f, "ledger": ledger[k].get(f) if k in ledger else None, "live": lv.get(f)} for k, lv in sorted(live.items()) for f in COMPARE_FIELDS if k not in ledger or ledger[k].get(f) != lv.get(f)] + [{"mr": f"{k[0]}#{k[1]}", "field": "extra_open", "ledger": "open", "live": None} for k in extra]
    tf, mm, all_errs = len(live) * len(COMPARE_FIELDS) + len(extra), sum(1 for k, lv in live.items() if k in ledger and all(ledger[k].get(f) == lv.get(f) for f in COMPARE_FIELDS)), inc["errors"] + live_errs
    res = {"ok": not all_errs, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "total_mrs": len(live), "matched_mrs": mm, "field_match_rate": round(100.0 * (tf - len(mm_list)) / tf, 2) if tf else 100.0, "full_calls": full_calls, "incr_calls": inc["calls"], "call_reduction_pct": round(100.0 * (1 - inc["calls"] / full_calls), 2) if full_calls else 0.0, "full_wall_s": full_wall, "incr_wall_s": inc["wall_s"], "wall_reduction_pct": round(100.0 * (1 - inc["wall_s"] / full_wall), 2) if full_wall else 0.0, "refreshed": inc["refreshed"], "skipped": inc["skipped"], "ancient_skipped": inc["ancient_skipped"], "mismatches": mm_list[:20], "errors": all_errs}
    os.makedirs(os.path.dirname(os.path.abspath(shadow_log)) or ".", exist_ok=True)
    with open(shadow_log, "a", encoding="utf-8") as f: f.write(json.dumps(res, ensure_ascii=False) + "\n")
    return res
def ack_ledger(db_path: str = DEFAULT_DB, *, repo: str | None = None, mr: int | None = None, sha: str | None = None, item_id: int | None = None, note: str = "", clear: bool = False) -> dict:
    clean_note = note.strip()
    with contextlib.closing(_open_db(db_path)) as con, con:
        if item_id is not None:
            iid = int(item_id)
            if clear:
                con.execute("UPDATE item_meta SET decided_note='',decided_shas='{}' WHERE item_id=?", (iid,))
                return {"ok": True, "item_id": iid, "decided_note": "", "decided_shas": {}}
            if not clean_note: return {"ok": False, "error": "require non-empty --note for --item (or --clear)"}
            shas: dict[str, str] = {}
            row = con.execute("SELECT linked_mrs FROM item_meta WHERE item_id=?", (iid,)).fetchone()
            try: linked = json.loads(str(row["linked_mrs"] or "[]")) if row else []
            except Exception: linked = []
            for key in (linked if isinstance(linked, list) else []):
                if not isinstance(key, str) or "#" not in key: continue
                rp, _, num = key.rpartition("#")
                try: miid = int(num)
                except Exception: continue
                mr_row = con.execute("SELECT head_sha FROM mrs WHERE repo=? AND iid=? AND state='open'", (rp, miid)).fetchone()
                sha_v = str(mr_row["head_sha"] or "").strip() if mr_row else ""
                if sha_v: shas[key] = sha_v
            con.execute("INSERT INTO item_meta(item_id,decided_note,decided_shas) VALUES(?,?,?) ON CONFLICT(item_id) DO UPDATE SET decided_note=excluded.decided_note,decided_shas=excluded.decided_shas", (iid, clean_note, json.dumps(shas, ensure_ascii=False, sort_keys=True)))
            return {"ok": True, "item_id": iid, "decided_note": clean_note, "decided_shas": shas}
        if not repo or mr is None: return {"ok": False, "error": "require --item or (--repo and --mr)"}
        rp = repo if "/" in repo else next((s["repo"] for s in _specs(None) if s["repo"].endswith(f"/{repo}")), repo)
        if clear: con.execute("UPDATE mrs SET owner_ack_sha='',decided_note='' WHERE repo=? AND iid=?", (rp, int(mr))); return {"ok": True, "repo": rp, "mr": int(mr), "owner_ack_sha": "", "decided_note": ""}
        row = con.execute("SELECT head_sha FROM mrs WHERE repo=? AND iid=?", (rp, int(mr))).fetchone()
        if not row or not row["head_sha"]: return {"ok": False, "error": f"{rp}#{mr} not in ledger (or empty head_sha); sync first"}
        cur_sha = str(row["head_sha"]); ack_sha = cur_sha if (not sha or (len(sha) >= 7 and cur_sha.startswith(sha))) else sha
        con.execute("UPDATE mrs SET owner_ack_sha=?,decided_note=? WHERE repo=? AND iid=?", (ack_sha, clean_note, rp, int(mr))); return {"ok": True, "repo": rp, "mr": int(mr), "owner_ack_sha": ack_sha, "decided_note": clean_note}
def query_ledger(db_path: str = DEFAULT_DB, *, repo: str | None = None, mr: int | None = None, state: str = "open", workstream: str | None = None, include_items: bool = False, unacked: bool = False) -> dict:
    if not os.path.exists(db_path): return {"ok": True, "mrs": [], "items": []}
    with contextlib.closing(_open_db(db_path, ro=True)) as con:
        wh = ([("state=?", state)] if state and state != "all" else []) + ([("repo=?" if "/" in repo else "repo LIKE ?", repo if "/" in repo else f"%/{repo}")] if repo else []) + ([("iid=?", int(mr))] if mr is not None else []) + ([("workstream=?", workstream)] if workstream else [])
        clauses = [c for c, _ in wh] + (["(owner_ack_sha='' OR head_sha='' OR owner_ack_sha!=head_sha)"] if unacked else [])
        mrs = [dict(r) for r in con.execute("SELECT * FROM mrs" + (f" WHERE {' AND '.join(clauses)}" if clauses else "") + " ORDER BY repo,iid", [v for _, v in wh])]
        iwh = ["status IN ('planned','working','waiting','needs_you')"] + (["workstream=?"] if workstream else []) + (["decided_note=''"] if unacked else [])
        items = [dict(r) for r in con.execute(f"SELECT * FROM item_meta WHERE {' AND '.join(iwh)} ORDER BY item_id DESC", [workstream] if workstream else [])] if include_items else []
        return {"ok": True, "mrs": mrs, "items": items}
def render_md(data: dict) -> str:
    lines = ["| Repo | MR | Draft | Author | Merge | Approval | CI | Unres | Ack | WS | Title |", "|---|---:|:---:|---|---|---|---|---:|:---:|---|---|"] + [f"| {r['repo'].split('/')[-1]} | !{r['iid']} | {'Y' if r['draft'] else ''} | {r['author']} | {r['merge_status']} | {r['approval'] or '-'} | {r['ci_summary']} | {r['unresolved_threads']} | {'Y' if r.get('owner_ack_sha') and r['owner_ack_sha'] == r.get('head_sha') else ''} | {r['workstream']} | {str(r['title'] or '').replace('|', '/')[:44]} |" for r in data["mrs"]]
    if data.get("items"): lines += ["", "| Item | Bot | Status | WS | Linked MRs | Decided |", "|---:|---|---|---|---|---|"] + [f"| #{i['item_id']} | {i['bot']} | {i['status']} | {i['workstream']} | {i['linked_mrs']} | {str(i.get('decided_note') or '').replace('|', '/')[:32]} |" for i in data["items"]]
    return "\n".join(lines) + "\n"
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__); ap.add_argument("--db", default=DEFAULT_DB); sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("sync"); ps.add_argument("--repo", action="append"); ps.add_argument("--ttl", type=int, default=3600); ps.add_argument("--running-ttl", type=int, default=300); ps.add_argument("--ancient-days", type=int, default=30); ps.add_argument("--ancient-ttl", type=int, default=86400); ps.add_argument("--items-db", default=DEFAULT_ITEMS_DB); ps.add_argument("--shadow", action="store_true"); ps.add_argument("--shadow-log", default=DEFAULT_SHADOW); ps.add_argument("--json", action="store_true", dest="as_json"); g = ps.add_mutually_exclusive_group(); g.add_argument("--full", action="store_true"); g.add_argument("--incremental", action="store_true")
    pa = sub.add_parser("ack"); pa.add_argument("--repo"); pa.add_argument("--mr", type=int); pa.add_argument("--sha"); pa.add_argument("--item", type=int); pa.add_argument("--note", default=""); pa.add_argument("--clear", action="store_true")
    for n in ("query", "render"):
        p = sub.add_parser(n); p.add_argument("--repo"); p.add_argument("--mr", type=int); p.add_argument("--state", default="open"); p.add_argument("--workstream"); p.add_argument("--items", action="store_true"); p.add_argument("--unacked", action="store_true")
        if n == "query": gq = p.add_mutually_exclusive_group(); gq.add_argument("--json", action="store_true", dest="as_json"); gq.add_argument("--md", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "sync":
        res = (shadow_compare if a.shadow else sync_ledger)(a.db, items_db=a.items_db, repos=a.repo, ttl=a.ttl, running_ttl=a.running_ttl, ancient_days=a.ancient_days, ancient_ttl=a.ancient_ttl, **({"shadow_log": a.shadow_log} if a.shadow else {"full": bool(a.full)}))
        print(json.dumps(res, ensure_ascii=False, indent=2 if a.shadow else None)); return 0 if res.get("ok") else 1
    if a.cmd == "ack": res = ack_ledger(a.db, repo=a.repo, mr=a.mr, sha=a.sha, item_id=a.item, note=a.note, clear=a.clear); print(json.dumps(res, ensure_ascii=False)); return 0 if res.get("ok") else 1
    data = query_ledger(a.db, repo=a.repo, mr=a.mr, state=a.state, workstream=a.workstream, include_items=a.items, unacked=a.unacked)
    sys.stdout.write(render_md(data) if (a.cmd == "render" or getattr(a, "md", False)) else json.dumps(data, ensure_ascii=False, indent=2) + "\n"); return 0
if __name__ == "__main__": sys.exit(main())
