#!/usr/bin/env python3
"""Lightweight shared SQLite incremental ledger for open MRs and active Orca items (stdlib)."""
from __future__ import annotations
import argparse, concurrent.futures as cf, contextlib, datetime as dt, fcntl, glob, json, os, re, sqlite3, subprocess, sys, time
from pathlib import Path
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import work_ledger_client as wlc


def _jload(p: str) -> dict:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


_PROF = _jload(os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json"))
_CFG = _PROF.get("mr_ledger") if isinstance(_PROF.get("mr_ledger"), dict) else {}
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROF.get("orca_root") or os.path.expanduser("~/.orca"))
DEFAULT_DB = os.environ.get("ORCA_MR_LEDGER_DB") or os.path.join(ORCA_ROOT, "state", "mr_item_ledger.sqlite")
DEFAULT_ITEMS_DB = os.path.join(ORCA_ROOT, "bot-items.sqlite")
DEFAULT_SHADOW = os.path.join(ORCA_ROOT, "state", "mr_ledger_shadow.jsonl")


def _wl_sync_local(db_path: str) -> list:
    results = []
    try:
        wl_db = wlc.resolve_db_path(local_state=db_path, default_local=DEFAULT_DB)
        if not wl_db or not os.path.isfile(wl_db):
            return results
        if not os.path.isfile(db_path):
            return results
        wl = wlc.load_work_ledger(_SCRIPT_DIR)
        if wl is None:
            raise RuntimeError("work_ledger_unavailable")
        loc = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True, timeout=2.0)
        loc.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in loc.execute("SELECT * FROM mrs")]
        finally:
            loc.close()
        conn = wl.connect(wl_db, writable=True)
        synced = routed = 0
        try:
            for r in rows:
                repo = str(r.get("repo") or "")
                try:
                    iid = int(r.get("iid") or 0)
                except Exception:
                    iid = 0
                raw_state = str(r.get("state") or "open")
                state = raw_state if raw_state in wl.MR_STATES else ("closed" if raw_state == "archived" else "open")
                try:
                    linked = json.loads(str(r.get("linked_item_ids") or "[]"))
                except Exception:
                    linked = []
                if not isinstance(linked, list):
                    linked = []
                existing = conn.execute("SELECT * FROM mrs WHERE repo=? AND iid=?", (repo, iid)).fetchone()
                existing_links = set(str(x) for x in (wl._mr_issue_ids(conn, repo, iid) if hasattr(wl, "_mr_issue_ids") else []))
                new_linked = []
                for raw in linked:
                    try:
                        issue = wl._resolve_issue_by_item(conn, raw)
                    except Exception:
                        issue = None
                    if issue is not None and str(issue["id"]) not in existing_links and raw not in new_linked:
                        new_linked.append(raw)

                def _pick_str(key, default=""):
                    val = str(r.get(key) or "")
                    if val:
                        return val
                    return str(existing[key]) if existing is not None and existing[key] is not None else default

                def _omit_if_same(key, val):
                    if existing is not None and existing[key] == val:
                        return None
                    return val

                head_val = str(r.get("head_sha") or "")
                if not head_val and existing is not None:
                    head_val = str(existing["head_sha"] or "")
                author_val = _pick_str("author")
                title_val = _pick_str("title")
                source_branch_val = _pick_str("source_branch")
                target_branch_val = _pick_str("target_branch")
                merged_at_val = _pick_str("merged_at") or None
                ci_summary_val = _pick_str("ci_summary")
                merge_status_val = _pick_str("merge_status")
                approval_val = _pick_str("approval")
                reviewers_val = _pick_str("reviewers")
                draft_val = int(r.get("draft") or 0)
                unresolved_val = int(r.get("unresolved_threads") or 0)
                updated_val = str(r.get("updated_at") or "") or None
                acc_id = str(r.get("acceptance_id") or "") or None
                res = wl.record_mr_sync(
                    conn,
                    repo=repo,
                    iid=iid,
                    state=state,
                    head_sha=head_val,
                    title=_omit_if_same("title", title_val) if title_val else None,
                    author=_omit_if_same("author", author_val) if author_val else None,
                    source_branch=_omit_if_same("source_branch", source_branch_val) if source_branch_val else None,
                    target_branch=_omit_if_same("target_branch", target_branch_val) if target_branch_val else None,
                    merged_at=_omit_if_same("merged_at", merged_at_val),
                    ci_summary=_omit_if_same("ci_summary", ci_summary_val) if ci_summary_val else None,
                    merge_status=_omit_if_same("merge_status", merge_status_val) if merge_status_val else None,
                    approval=_omit_if_same("approval", approval_val) if approval_val else None,
                    draft=_omit_if_same("draft", draft_val),
                    updated_at=updated_val,
                    reviewers=_omit_if_same("reviewers", reviewers_val) if reviewers_val else None,
                    unresolved_threads=_omit_if_same("unresolved_threads", unresolved_val),
                    linked_item_ids=(new_linked or None),
                    acceptance_id=acc_id,
                    source_channel="c3",
                )
                route_res = None
                if res.get("recorded"):
                    synced += 1
                    if res.get("anchor_level") == "misc":
                        mr_row = conn.execute("SELECT author_role FROM mrs WHERE repo=? AND iid=?", (repo, iid)).fetchone()
                        if mr_row is not None and mr_row["author_role"] == "collaborator":
                            route_res = wl.record_mr_route(conn, repo=repo, iid=iid,
                                                           workstream=(str(r.get("workstream") or "") or None),
                                                           author_role="collaborator", source_channel="c3")
                            if route_res.get("recorded"):
                                routed += 1
                results.append({"outcome": res, "route_outcome": route_res, "repo": repo, "iid": iid})
        finally:
            conn.close()
        wlc.emit_telemetry("mr_ledger", "work_ledger_mr_sync", "ok", "", synced=synced, routed=routed)
    except Exception as exc:
        wlc.emit_telemetry("mr_ledger", "work_ledger_mr_sync", "error", type(exc).__name__ + ":" + str(exc)[:160])
    return results


def _wl_ingest_quick(db_path: str) -> None:
    try:
        wl_db = wlc.resolve_db_path(local_state=db_path, default_local=DEFAULT_DB)
        if not wl_db or not os.path.isfile(wl_db):
            return
        res = wlc.run_quick_ingest(wl_db, env=dict(os.environ), script_dir=_SCRIPT_DIR, timeout=20)
        wlc.emit_telemetry("mr_ledger", "ingest_orca_quick", "ok" if res.get("ok") else "error",
                           res.get("reason") or "", rc=res.get("rc"), timeout=res.get("timeout"))
    except Exception as exc:
        wlc.emit_telemetry("mr_ledger", "ingest_orca_quick", "error", type(exc).__name__ + ":" + str(exc)[:160])
COMPARE_FIELDS = ("head_sha", "state", "draft", "author", "title", "merge_status", "approval", "ci_summary", "unresolved_threads", "target_branch")
MR_DATA_COLS = ("head_sha", "state", "draft", "author", "title", "merge_status", "approval", "ci_summary", "unresolved_threads", "updated_at", "merged_at", "source_branch", "target_branch", "reviewers")
MR_COLS = ("repo", "iid") + MR_DATA_COLS
SCHEMA = """CREATE TABLE IF NOT EXISTS mrs(repo TEXT NOT NULL,iid INTEGER NOT NULL,head_sha TEXT DEFAULT '',state TEXT DEFAULT 'open',draft INTEGER DEFAULT 0,author TEXT DEFAULT '',title TEXT DEFAULT '',merge_status TEXT DEFAULT '',approval TEXT DEFAULT '',ci_summary TEXT DEFAULT '',unresolved_threads INTEGER DEFAULT 0,updated_at TEXT DEFAULT '',merged_at TEXT DEFAULT '',last_synced_at INTEGER DEFAULT 0,workstream TEXT DEFAULT '',owner_ack_sha TEXT DEFAULT '',decided_note TEXT DEFAULT '',track TEXT DEFAULT '',track_source TEXT DEFAULT '',track_override TEXT DEFAULT '',source_branch TEXT DEFAULT '',target_branch TEXT DEFAULT '',reviewers TEXT DEFAULT '',linked_item_ids TEXT DEFAULT '[]',PRIMARY KEY(repo,iid));
CREATE TABLE IF NOT EXISTS item_meta(item_id INTEGER PRIMARY KEY,bot TEXT DEFAULT '',status TEXT DEFAULT '',workstream TEXT DEFAULT '',linked_mrs TEXT DEFAULT '[]',updated_at INTEGER DEFAULT 0,decided_note TEXT DEFAULT '',decided_shas TEXT DEFAULT '{}',wait_kind TEXT DEFAULT '',wait_until TEXT DEFAULT '',wait_ts INTEGER DEFAULT 0,wait_shas TEXT DEFAULT '{}',track TEXT DEFAULT '',track_source TEXT DEFAULT '',track_override TEXT DEFAULT '',latest_event_id INTEGER DEFAULT 0,latest_summary TEXT DEFAULT '',blocker TEXT DEFAULT '',next_step TEXT DEFAULT '',title TEXT DEFAULT '',wait_note TEXT DEFAULT '',wait_note_raw TEXT NOT NULL DEFAULT '',recent_events_json TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS broadcast_seen(entity_key TEXT PRIMARY KEY,entity_kind TEXT NOT NULL,section TEXT NOT NULL,last_fingerprint TEXT NOT NULL,last_shown_slot TEXT DEFAULT '',last_shown_at INTEGER DEFAULT 0,shown_count INTEGER DEFAULT 1);"""
_NEW_COLS = {
    "mrs": (
        ("track", "TEXT DEFAULT ''"),
        ("track_source", "TEXT DEFAULT ''"),
        ("track_override", "TEXT DEFAULT ''"),
        ("source_branch", "TEXT DEFAULT ''"),
        ("target_branch", "TEXT DEFAULT ''"),
        ("reviewers", "TEXT DEFAULT ''"),
        ("linked_item_ids", "TEXT DEFAULT '[]'"),
        ("merged_at", "TEXT DEFAULT ''"),
    ),
    "item_meta": (
        ("decided_shas", "TEXT DEFAULT '{}'"),
        ("wait_kind", "TEXT DEFAULT ''"),
        ("wait_until", "TEXT DEFAULT ''"),
        ("wait_ts", "INTEGER DEFAULT 0"),
        ("wait_shas", "TEXT DEFAULT '{}'"),
        ("track", "TEXT DEFAULT ''"),
        ("track_source", "TEXT DEFAULT ''"),
        ("track_override", "TEXT DEFAULT ''"),
        ("latest_event_id", "INTEGER DEFAULT 0"),
        ("latest_summary", "TEXT DEFAULT ''"),
        ("blocker", "TEXT DEFAULT ''"),
        ("next_step", "TEXT DEFAULT ''"),
        ("title", "TEXT DEFAULT ''"),
        ("wait_note", "TEXT DEFAULT ''"),
        ("wait_note_raw", "TEXT NOT NULL DEFAULT ''"),
        ("recent_events_json", "TEXT NOT NULL DEFAULT '[]'"),
    ),
}
_MR_INSERT_COLS = MR_COLS + ("last_synced_at", "workstream")
UPSERT_MR = (
    "INSERT INTO mrs(" + ",".join(_MR_INSERT_COLS) + ") VALUES(" + ",".join("?" * len(_MR_INSERT_COLS)) + ") "
    "ON CONFLICT(repo,iid) DO UPDATE SET "
    + ",".join(
        "merged_at=CASE WHEN mrs.merged_at != '' AND excluded.state = 'merged' THEN mrs.merged_at ELSE excluded.merged_at END"
        if c == "merged_at" else c + "=excluded." + c
        for c in MR_DATA_COLS + ("last_synced_at", "workstream")
    )
)
_ITEM_INSERT_COLS = ("item_id", "bot", "status", "workstream", "linked_mrs", "updated_at", "wait_kind", "wait_until", "wait_ts", "wait_shas", "latest_event_id", "latest_summary", "blocker", "next_step", "title", "wait_note", "wait_note_raw", "recent_events_json")
UPSERT_ITEM = (
    "INSERT INTO item_meta(" + ",".join(_ITEM_INSERT_COLS) + ") VALUES(" + ",".join("?" * len(_ITEM_INSERT_COLS)) + ") "
    "ON CONFLICT(item_id) DO UPDATE SET "
    + ",".join(c + "=excluded." + c for c in _ITEM_INSERT_COLS if c != "item_id")
)


def _ensure_cols(con: sqlite3.Connection) -> None:
    changed = merged_at_added = False
    for table, cols in _NEW_COLS.items():
        have = {r[1] for r in con.execute("PRAGMA table_info(" + table + ")")}
        for col, decl in cols:
            if col not in have:
                con.execute("ALTER TABLE " + table + " ADD COLUMN " + col + " " + decl)
                changed = True
                if table == "mrs" and col == "merged_at":
                    merged_at_added = True
    if merged_at_added:
        con.execute("UPDATE mrs SET merged_at = CASE WHEN last_synced_at > 0 THEN strftime('%Y-%m-%dT%H:%M:%SZ', last_synced_at, 'unixepoch') ELSE updated_at END WHERE state='merged' AND merged_at=''")
    if changed:
        con.commit()


def _open_db(path: str, ro: bool = False) -> sqlite3.Connection:
    if not ro:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    con = sqlite3.connect("file:" + path + "?mode=ro" if ro else path, uri=ro, timeout=5.0)
    if not ro:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        con.executescript("PRAGMA journal_mode=WAL;" + SCHEMA)
        _ensure_cols(con)
    con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con


def _ts(v: str | None) -> float:
    try:
        t = dt.datetime.fromisoformat(str(v or "").strip().replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp()
    except Exception:
        return 0.0


ANCIENT_TORCH_DAYS = 30


def _is_torch_repo(repo: str) -> bool:
    rp = str(repo or "").rstrip("/")
    if not rp:
        return False
    if rp.rsplit("/", 1)[-1].lower() == "torch":
        return True
    for s in (_CFG.get("repos") or []):
        if isinstance(s, dict) and str(s.get("repo") or "").rstrip("/") == rp and str(s.get("code") or "") == "to":
            return True
    return False


def _is_ancient_torch_mr(mr: dict, now: float | None = None) -> bool:
    if not _is_torch_repo(str(mr.get("repo") or "")):
        return False
    ts = _ts(str(mr.get("updated_at") or ""))
    if ts <= 0:
        return False
    cur = time.time() if now is None else now
    return (cur - ts) / 86400.0 > ANCIENT_TORCH_DAYS


_WAIT_TAG_RE = re.compile(r"\[wait:([A-Za-z0-9_-]+)(?:\|([^\]]*))?\]")
_WAIT_BARE_RE = re.compile(r"(?:^|\s)wait:([A-Za-z0-9_-]+)(?:\|([^\n]*))?")
_URL_MR_RE = re.compile(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:merge_requests|pull)/(\d+)")
_REF_HEAD_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)\s*)?([!#])\s*(\d+)")
_LIST_CONT_RE = re.compile(r"\s*[,/]\s*([!#])?\s*(\d+)")
_RANGE_CONT_RE = re.compile(r"-\s*([!#])?\s*(\d+)")
_BARE_MR_RE = re.compile(r"(?<![A-Za-z0-9_.-])!(\d+)(?!\d)")
_TAG_TRACK_RE = re.compile(r"\[track:([A-Za-z0-9_-]+)\]", re.I)
_ITEM_ACTIVE = ("needs_you", "working", "waiting", "planned")


def _normalize_wait_kind(raw) -> str:
    try:
        if _SCRIPT_DIR not in sys.path:
            sys.path.insert(0, _SCRIPT_DIR)
        from common import protocols
        return protocols.normalize_wait_kind(raw) or ""
    except Exception:
        return ""


def parse_wait_tag(note: str) -> dict:
    text = note or ""
    m = _WAIT_TAG_RE.search(text)
    if not m:
        m = _WAIT_BARE_RE.search(text)
    if not m:
        return {"kind": "", "until": "", "mr": "", "mrs": "", "reason": "", "kvs": {}}
    kvs = {}
    for part in (m.group(2) or "").split("|"):
        if "=" in part:
            k, _, v = part.partition("=")
            kvs[k.strip()] = v.strip()
    mr_scoped = kvs.get("mr", "") or kvs.get("mrs", "")
    return {"kind": _normalize_wait_kind(m.group(1)), "until": kvs.get("until", ""), "mr": mr_scoped, "mrs": mr_scoped, "reason": kvs.get("reason", ""), "kvs": kvs}


_HANDOFF_TAG_RE = re.compile(r"\[handoff:[^\]]*\]", re.I)


def _strip_wait_tag(note: str) -> str:
    s = _WAIT_TAG_RE.sub(" ", note or "")
    s = _HANDOFF_TAG_RE.sub(" ", s)
    s = re.sub(r"(?:^|\s)wait:[A-Za-z0-9_-]+(?:\|[^\n]*)?", " ", s)
    s = re.sub(r"^\s*handoff:[A-Za-z0-9_-]+(?:\|[^\n]*)?", " ", s)
    return " ".join(s.split())


def _repo_cfg_map() -> dict[str, dict]:
    return {str(r["repo"]).strip(): r for r in (_CFG.get("repos") or []) if isinstance(r, dict) and str(r.get("repo") or "").strip()}


def _cfg_list(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip().lower() for x in (v if isinstance(v, (list, tuple, set)) else []) if str(x).strip()]


def _repo_terms(rp: str, c: dict) -> list[str]:
    names = [rp.lower(), rp.split("/")[-1].lower()]
    for k in ("aliases", "keywords"):
        names.extend(_cfg_list(c.get(k)))
    for k in ("code", "workstream"):
        v = str(c.get(k) or "").strip().lower()
        if v:
            names.append(v)
    return list(dict.fromkeys(n for n in names if n))


def _repo_alias_map(repo_list: list[str], extra_aliases: dict[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    cfg = _repo_cfg_map()
    for rp in repo_list or []:
        rp = str(rp or "").strip()
        if not rp:
            continue
        for a in _repo_terms(rp, cfg.get(rp) or {}):
            out.setdefault(a, rp)
    if isinstance(extra_aliases, dict):
        for a, rp in extra_aliases.items():
            a_s, rp_s = str(a or "").strip().lower(), str(rp or "").strip()
            if a_s and rp_s:
                out.setdefault(a_s, rp_s)
    return out


def _kw_repos(text: str, repo_list: list[str]) -> set[str]:
    kw, out, cfg = (text or "").lower(), set(), _repo_cfg_map()
    for rp in repo_list or []:
        rp = str(rp or "").strip()
        if not rp:
            continue
        c = cfg.get(rp) or {}
        kws = [rp.lower(), rp.split("/")[-1].lower()] + _cfg_list(c.get("keywords"))
        tight = [k for k in _cfg_list(c.get("aliases")) + [str(c.get("workstream") or "").strip().lower()] if len(k) >= 4]
        if any(k and k in kw for k in kws) or any(k and re.search(r"(?<![a-z0-9_])" + re.escape(k) + r"(?![a-z0-9_])", kw) for k in tight):
            out.add(rp)
    return out


def _explicit_repos(text: str, aliases: dict[str, str]) -> set[str]:
    out: set[str] = set()
    for rp, _ in _URL_MR_RE.findall(text or ""):
        c = aliases.get(rp.strip().lower(), "")
        if c:
            out.add(c)
    blob = _URL_MR_RE.sub(" ", text or "")
    for m in _REF_HEAD_RE.finditer(blob):
        raw_alias = (m.group(1) or "").strip().lower()
        c = aliases.get(raw_alias, "") if raw_alias else ""
        if c:
            out.add(c)
    return out


def _parse_continuation(text: str, pos: int) -> tuple[list[tuple[str, int]], int]:
    items: list[tuple[str, int]] = []
    n = len(text)
    while pos < n:
        m = _RANGE_CONT_RE.match(text, pos)
        if m:
            items.append(("range", int(m.group(2))))
            pos = m.end()
            continue
        m = _LIST_CONT_RE.match(text, pos)
        if m:
            items.append(("single", int(m.group(2))))
            pos = m.end()
            continue
        break
    return items, pos


def _extract_mrs(primary: str, context: str, repo_list: list[str], unique_open_iids: dict[int, str] | None, extra_aliases: dict[str, str] | None, open_iids_by_repo: dict[str, set[int]] | None = None) -> list[str]:
    aliases = _repo_alias_map(repo_list, extra_aliases)
    repos = list(repo_list or [])
    uoi = unique_open_iids or {}
    open_map = {str(k): {int(x) for x in v} for k, v in (open_iids_by_repo or {}).items()}
    text = primary or ""
    found: set[str] = set()
    explicit_repos: set[str] = set()
    for rp, num in _URL_MR_RE.findall(text):
        c = aliases.get(rp.strip().lower(), "")
        if c:
            explicit_repos.add(c)
            if c not in open_map or int(num) in open_map[c]:
                found.add(c + "#" + num)
    blob = _URL_MR_RE.sub(" ", text)
    for m in _REF_HEAD_RE.finditer(blob):
        raw_alias = (m.group(1) or "").strip().lower()
        c = aliases.get(raw_alias, "") if raw_alias else ""
        if c:
            explicit_repos.add(c)
    ctx_explicit = _explicit_repos(context or "", aliases)
    if len(explicit_repos) == 1:
        explicit_repo = next(iter(explicit_repos))
    elif explicit_repos:
        explicit_repo = ""
    else:
        explicit_repo = next(iter(ctx_explicit)) if len(ctx_explicit) == 1 else ""
    kw_repos = _kw_repos((context or "") + " " + blob, repos)
    kw_repo = next(iter(kw_repos)) if len(kw_repos) == 1 else ""
    pos = 0
    n = len(blob)
    while pos < n:
        m = _REF_HEAD_RE.search(blob, pos)
        if not m:
            break
        raw_alias = (m.group(1) or "").strip()
        sym = m.group(2)
        num = int(m.group(3))
        alias_repo = aliases.get(raw_alias.lower(), "") if raw_alias else ""
        cont, endpos = _parse_continuation(blob, m.end())
        refs: list[tuple[str, int]] = [("single", num)] + cont
        if not alias_repo and sym == "#":
            pos = endpos
            continue
        base_repo = alias_repo
        # expand ranges against known open MRs of the resolved repo
        prev_single = None
        for kind, val in refs:
            if kind == "single":
                prev_single = val
                repo = base_repo
                if not repo:
                    if sym == "#":
                        continue
                    repo = explicit_repo or kw_repo or uoi.get(val) or uoi.get(str(val), "")
                if repo:
                    if repo in open_map and val not in open_map[repo]:
                        continue
                    found.add(repo + "#" + str(val))
            else:
                repo = base_repo
                lo = min(prev_single if prev_single is not None else val, val)
                hi = max(prev_single if prev_single is not None else val, val)
                if not repo:
                    candidates = [rp for rp, iids in open_map.items() if any(lo <= i <= hi for i in iids)]
                    if len(candidates) == 1:
                        repo = candidates[0]
                if repo and repo in open_map:
                    for iid in sorted(open_map[repo]):
                        if lo <= iid <= hi:
                            found.add(repo + "#" + str(iid))
        pos = max(endpos, m.end())
    return sorted(found)


def extract_item_mrs(title: str, refs: str, wait_note: str, repo_list: list[str], unique_open_iids: dict[int, str] | None = None, extra_aliases: dict[str, str] | None = None, open_iids_by_repo: dict[str, set[int]] | None = None, comments: list[str] | None = None) -> list[str]:
    parts = [title or "", refs or "", wait_note or ""] + [c or "" for c in (comments or [])]
    blob = " ".join(x for x in parts if x)
    return _extract_mrs(blob, blob, repo_list, unique_open_iids, extra_aliases, open_iids_by_repo)


def extract_wait_target_mrs(title: str, refs: str, wait_note: str, repo_list: list[str], unique_open_iids: dict[int, str] | None = None, extra_aliases: dict[str, str] | None = None, open_iids_by_repo: dict[str, set[int]] | None = None) -> list[str]:
    tag = parse_wait_tag(wait_note or "")
    context = " ".join(x for x in (title or "", refs or "") if x)
    scoped = str(tag.get("mr") or "").strip()
    if scoped:
        return _extract_mrs(scoped, context, repo_list, unique_open_iids, extra_aliases, open_iids_by_repo)
    outer = _strip_wait_tag(wait_note or "")
    blob = " ".join(x for x in (context, outer) if x)
    return _extract_mrs(blob, blob, repo_list, unique_open_iids, extra_aliases, open_iids_by_repo)


def _parse_shas(v) -> dict:
    if isinstance(v, dict):
        return v
    try:
        d = json.loads(v or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _parse_iso_local(val: str, tz_h: int) -> dt.datetime | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone(dt.timedelta(hours=tz_h)))


def _check_wait_until(wu: str, now_ms: int, tz_offset_h: int = 8) -> tuple[bool, str]:
    s = str(wu or "").strip()
    if not s:
        return True, ""
    ud = _parse_iso_local(s, tz_offset_h)
    if ud is None:
        return False, ""
    tz = dt.timezone(dt.timedelta(hours=tz_offset_h))
    ud_l = ud.astimezone(tz)
    now_l = dt.datetime.fromtimestamp(now_ms / 1000.0, tz)
    if any(c in s for c in ("T", " ", ":")):
        if now_ms > int(ud.timestamp() * 1000):
            return False, ""
        label = ud_l.strftime("%H:%M") if ud_l.date() == now_l.date() else ud_l.strftime("%m-%d %H:%M")
    else:
        if now_l.date() > ud_l.date():
            return False, ""
        label = ud_l.strftime("%m-%d")
    return True, label


def resolve_deferred_mr(mr_row: dict, items_by_mr: dict[str, list[dict]], now_ms: int, tz_offset_h: int = 8, allow_external_approval: bool = True) -> dict | None:
    if not isinstance(mr_row, dict):
        return None
    acked = bool(mr_row.get("acked"))
    if not acked:
        oa, hs = str(mr_row.get("owner_ack_sha") or "").strip(), str(mr_row.get("head_sha") or "").strip()
        acked = bool(oa and hs and oa == hs)
    if acked:
        return {"kind": "acked", "label": "已表态"}
    repo, iid = str(mr_row.get("repo") or ""), mr_row.get("num", mr_row.get("iid"))
    if not repo or iid is None:
        return None
    key, head_sha, upd_ms = repo + "#" + str(iid), str(mr_row.get("head_sha") or "").strip(), mr_row.get("updated_ms")
    for it in (items_by_mr.get(key) or []):
        if not isinstance(it, dict) or str(it.get("status") or "") != "waiting":
            continue
        wk, wu, dn = _normalize_wait_kind(it.get("wait_kind")), str(it.get("wait_until") or ""), str(it.get("decided_note") or "").strip()
        kind, ulabel = "", ""
        if wk == "owner_deferred":
            ok, ulabel = _check_wait_until(wu, now_ms, tz_offset_h)
            if ok:
                kind = "owner_deferred"
        elif wk == "external_approval":
            if allow_external_approval:
                ok, ulabel = _check_wait_until(wu, now_ms, tz_offset_h)
                if ok:
                    kind = "external_approval"
        elif dn:
            kind = "decided"
        if not kind:
            continue
        dshas = _parse_shas(it.get("decided_shas")) if kind == "decided" else {}
        if kind == "decided" and dshas:
            if not head_sha or str(dshas.get(key) or "").strip() != head_sha:
                continue
        else:
            shas = _parse_shas(it.get("wait_shas"))
            snap_sha = str(shas.get(key) or "").strip()
            if snap_sha:
                if not head_sha or head_sha != snap_sha:
                    continue
            else:
                wait_ts = int(it.get("wait_ts") or 0)
                if not (wait_ts > 0 and upd_ms is not None and int(upd_ms) > 0 and int(upd_ms) <= wait_ts):
                    continue
        item_id = it.get("item_id")
        if kind == "owner_deferred":
            label = ("暂缓至" + ulabel) if ulabel else "暂缓"
        elif kind == "external_approval":
            label = ("外批至" + ulabel) if ulabel else "外批"
        else:
            label = "已决"
        return {"kind": kind, "item_id": item_id, "label": label}
    return None


def _uname(x) -> str:
    if isinstance(x, str):
        return x.split("@", 1)[0].strip()
    u = x.get("user") if isinstance(x, dict) and isinstance(x.get("user"), dict) else {}
    if isinstance(x, dict):
        vals = (x.get("username"), x.get("login"), x.get("user_name"), u.get("username"))
    else:
        vals = ()
    return next((v.split("@", 1)[0].strip() for v in vals if isinstance(v, str) and v.strip()), "")


def _ws(repo: str, text: str, default: str = "") -> str:
    hay = (repo + " " + text).lower()
    return next((str(n) for n, kws in (_CFG.get("workstream_rules") or []) if any(str(k).lower() in hay for k in kws)), default or (repo.split("/")[-1] if repo else "other"))


def _specs(cli_repos: list[str] | None) -> list[dict]:
    cfg = [r for r in (_CFG.get("repos") or []) if isinstance(r, dict) and r.get("repo")]
    return cfg if not cli_repos else [{r["repo"]: r for r in cfg}.get(rp, {"repo": rp, "author": None, "workstream": ""}) for rp in cli_repos]


def _run_data(cmd: list[str], timeout: float = 25.0) -> tuple[dict | None, str | None]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            return None, "rc=" + str(p.returncode) + ":" + (p.stderr or p.stdout).strip()[:80]
        d = json.loads(p.stdout)
        data = d.get("data") if isinstance(d, dict) and d.get("status") == "success" else None
        return (data, None) if isinstance(data, dict) else (None, "bad response")
    except Exception as e:
        return None, type(e).__name__ + ":" + str(e)


def _fetch_list(repo: str, author: str | None) -> tuple[list[dict], bool, str | None]:
    tmpl = _CFG.get("list_cmd") or []
    if not tmpl:
        return [], False, "mr_ledger.list_cmd not configured"
    cmd = [str(t).format(repo=repo) for t in tmpl]
    if author:
        cmd += [str(_CFG.get("author_flag") or "--author"), author]
    data, err = _run_data(cmd, 20.0)
    arr = data.get("merge_requests") if data else None
    if err or not isinstance(arr, list):
        return [], False, err or "missing merge_requests"
    out = []
    for m in arr:
        if not isinstance(m, dict) or not isinstance(m.get("Number"), int):
            continue
        out.append({
            "repo": repo,
            "iid": m["Number"],
            "state": str(m.get("Status") or "open").lower(),
            "draft": int(bool(m.get("Draft"))),
            "title": " ".join(str(m.get("Title") or "").split()),
            "updated_at": str(m.get("UpdatedAt") or m.get("CreatedAt") or ""),
            "created_at": str(m.get("CreatedAt") or ""),
            "head_sha": str(m.get("SourceCommitId") or ""),
            "source_branch": str(m.get("SourceBranch") or m.get("SourceBranchName") or ""),
            "target_branch": str(m.get("TargetBranch") or m.get("TargetBranchName") or ""),
            "reviewers": "",
        })
    return out, len(arr) >= int(data.get("total_count") or len(arr)), None


def _reviewer_names(raw) -> list[str]:
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,;]", raw) if x.strip()]
    if not isinstance(raw, list):
        raw = [raw] if raw else []
    return sorted({u for u in (_uname(x) for x in raw) if u})


def _fetch_status(repo: str, iid: int, base: dict | None = None, ws: str = "") -> tuple[dict | None, str | None]:
    tmpl = _CFG.get("status_cmd") or []
    if not tmpl:
        return None, "mr_ledger.status_cmd not configured"
    data, err = _run_data([str(t).format(repo=repo, iid=iid) for t in tmpl], 25.0)
    if err or not data:
        return None, err or "empty status"
    mrd, mg, rv, ck, th = (data.get(k) or {} for k in ("merge_request", "mergeability", "review", "check_runs", "threads"))
    b = base or {}
    fc = mg.get("failed_checks") or []
    title = " ".join(str(mrd.get("title") or b.get("title") or "").split())
    mstat = "conflict" if ("checkNoConflict" in fc or mg.get("reason") == "conflict") else ("mergeable" if mg.get("mergeable") else str(mg.get("reason") or "blocked"))
    appr = ",".join(sorted({u for u in (_uname(x) for x in (rv.get("approved_by") or [])) if u}))
    rn, fl, csum = int(ck.get("running_count") or 0), int(ck.get("failed_count") or 0), str(ck.get("summary") or "unknown")
    ci = "running/failed(" + str(fl) + ")" if rn and fl else ("running" if rn else ("some_failed(" + str(fl) + ")" if fl else csum))
    src_b = str(mrd.get("source_branch") or mrd.get("sourceBranch") or b.get("source_branch") or "")
    tgt_b = str(mrd.get("target_branch") or mrd.get("targetBranch") or b.get("target_branch") or "")
    rev_raw = rv.get("reviewers")
    if not isinstance(rev_raw, list):
        rev_raw = mrd.get("reviewers")
    if not isinstance(rev_raw, list):
        rev_raw = b.get("reviewers") if isinstance(b.get("reviewers"), list) else b.get("reviewers") or []
    reviewers = _reviewer_names(rev_raw)
    return {
        "repo": repo,
        "iid": iid,
        "head_sha": str(mrd.get("source_commit_id") or b.get("head_sha") or ""),
        "state": str(mrd.get("status") or b.get("state") or "open").lower(),
        "draft": int(bool(mrd.get("draft", b.get("draft", 0)))),
        "author": _uname(mrd.get("created_by")) or str(b.get("author") or ""),
        "title": title,
        "merge_status": mstat,
        "approval": appr,
        "ci_summary": ci,
        "unresolved_threads": int(th.get("unresolved_count") or 0),
        "updated_at": str(b.get("updated_at") or mrd.get("updated_at") or ""),
        "merged_at": str(mrd.get("merged_at") or mrd.get("MergedAt") or b.get("merged_at") or ""),
        "workstream": _ws(repo, title + " " + src_b, ws),
        "source_branch": src_b,
        "target_branch": tgt_b,
        "reviewers": ",".join(reviewers),
    }, None


def _fetch_batch(specs: list[dict], select_fn, on_status=None):
    calls, errors, listed, results, queue = 0, [], set(), [], []
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        lfuts = {ex.submit(_fetch_list, s["repo"], s.get("author")): s for s in specs}
        for fut in cf.as_completed(lfuts):
            s, calls = lfuts[fut], calls + 1
            items, complete, err = fut.result()
            if err:
                errors.append("list " + s["repo"] + ": " + err)
                continue
            if complete:
                listed.add(s["repo"])
            queue.extend(select_fn(s, items, complete))
        sfuts = {ex.submit(_fetch_status, rp, iid, b, ws): (rp, iid, g) for rp, iid, b, ws, g in queue}
        for fut in cf.as_completed(sfuts):
            (rp, iid, g), calls = sfuts[fut], calls + 1
            rec, err = fut.result()
            if on_status:
                on_status(rp, iid, g, rec, err)
            else:
                results.append((rp, iid, g, rec, err))
    return calls, results, errors, listed


def _clean_text(val, max_chars: int = 0) -> str:
    s = str(val or "")
    s = re.sub(r"```.*?```", " ", s, flags=re.S)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = s.replace("**", " ").replace("__", " ")
    s = re.sub(r"(?m)^\s{0,3}(?:#{1,6}|[-*+]\s|>\s?)", " ", s)
    s = s.replace("|", "/").replace("`", "'")
    s = " ".join(s.split())
    if max_chars and len(s) > max_chars:
        s = s[:max_chars]
    return s


def _soft_cap_text(val, max_chars: int = 480, hard_limit: int = 500) -> str:
    """Whitespace-only compression with a soft natural-boundary close when overlong."""
    t = " ".join(str(val or "").split())
    if max_chars <= 0 or len(t) <= max_chars:
        return t
    cap = min(len(t), max(int(max_chars), int(hard_limit)))
    window = t[:cap]
    floor = max(1, int(max_chars * 0.6))
    for pat in (r"[。！？!?；;](?:[\"'”’）)\]】]?)", r"[，,、：:]", r"\s"):
        ends = [m.end() for m in re.finditer(pat, window)]
        ends = [e for e in ends if floor <= e <= cap]
        if ends:
            return window[: ends[-1]].rstrip() + "…"
    return t[:max_chars].rstrip() + "…"


def _fmt_event_time(ts_ms: int) -> str:
    try:
        tz = dt.timezone(dt.timedelta(hours=8))
        return dt.datetime.fromtimestamp(int(ts_ms) / 1000.0, tz).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _fmt_until_short(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    t = _parse_iso_local(s, 8)
    if t is None:
        return _clean_text(s, 32)
    if any(c in s for c in ("T", " ", ":")):
        return t.strftime("%m-%d %H:%M")
    return t.strftime("%m-%d")


def _build_blocker(tag: dict) -> str:
    kvs = tag.get("kvs") or {}
    parts: list[str] = []
    reviewer = str(kvs.get("reviewer") or kvs.get("review") or "").strip()
    if reviewer:
        parts.append("审:" + _clean_text(reviewer, 36))
    to = str(kvs.get("to") or "").strip()
    if to:
        parts.append("等" + _clean_text(to, 36))
    depends = str(kvs.get("depends") or "").strip()
    if depends:
        parts.append("依赖:" + _clean_text(depends, 48))
    until = _fmt_until_short(str(kvs.get("until") or tag.get("until") or ""))
    if until:
        parts.append("截:" + until)
    return " | ".join(parts)


def _is_system_comment(text: str) -> bool:
    s = (text or "").lstrip()
    return s.startswith("健康度巡检状态跃迁") or s.startswith("状态变更：") or s.startswith("状态变更:")


def _is_attachment_pointer(text: str) -> bool:
    s = (text or "").strip()
    if not s.startswith("@/"):
        return False
    rest = re.sub(r"@/\S+", " ", s)
    return len(re.findall(r"[\u4e00-\u9fff]", rest)) < 6


def _item_event_meta(src: sqlite3.Connection, uid: str, status: str, wait_note: str) -> dict:
    empty = {
        "latest_event_id": 0,
        "summary": "",
        "blocker": "",
        "next_step": "",
        "comment_texts": [],
        "wait_note_raw": "",
        "recent_events": [],
    }
    if status not in _ITEM_ACTIVE:
        return empty
    latest_row = src.execute("SELECT MAX(id) AS mid FROM item_events WHERE item_uid=?", (uid,)).fetchone()
    latest_event_id = int(latest_row["mid"] or 0) if latest_row else 0
    tag = parse_wait_tag(wait_note)
    wait_body = _strip_wait_tag(wait_note)
    wait_note_raw = _soft_cap_text(wait_body, 500, 500)
    recent_events: list[dict] = []
    comment_texts: list[str] = []
    try:
        rows = src.execute(
            "SELECT id,data,created_at FROM item_events WHERE item_uid=? AND kind='commented' ORDER BY created_at DESC, id DESC LIMIT 40",
            (uid,),
        ).fetchall()
    except Exception:
        rows = []
    for r in rows:
        try:
            d = json.loads(r["data"] or "{}")
        except Exception:
            d = {}
        text = str(d.get("text") or "") if isinstance(d, dict) else ""
        if not text.strip() or _is_system_comment(text) or _is_attachment_pointer(text):
            continue
        ts = int(r["created_at"] or 0)
        recent_events.append(
            {
                "id": int(r["id"] or 0),
                "ts": ts,
                "time": _fmt_event_time(ts),
                "text": _soft_cap_text(text, 480, 500),
            }
        )
        comment_texts.append(text)
        if len(recent_events) >= 3:
            break
    if wait_note_raw:
        summary = _soft_cap_text(wait_note_raw, 480, 480)
    elif recent_events:
        summary = _soft_cap_text(recent_events[0]["text"], 480, 480)
    else:
        summary = ""
    blocker = _build_blocker(tag)
    reason = str(tag.get("reason") or "").strip()
    next_step = _clean_text(reason, 60) if reason else ""
    return {
        "latest_event_id": latest_event_id,
        "summary": summary,
        "blocker": blocker,
        "next_step": next_step,
        "comment_texts": comment_texts,
        "wait_note_raw": wait_note_raw,
        "recent_events": recent_events,
    }


def _sync_items(con: sqlite3.Connection, items_db: str) -> int:
    if not items_db or not os.path.exists(items_db):
        return 0
    _ensure_cols(con)
    names = {str(d["id"]): str(d["name"]) for p in glob.glob(os.path.join(ORCA_ROOT, "bots", "*", "bot.json")) for d in [_jload(p)] if d.get("id") and d.get("name")}
    repo_list = [s["repo"] for s in _specs(None)]
    open_rows = [dict(r) for r in con.execute("SELECT repo,iid,head_sha,updated_at FROM mrs WHERE state='open'")]
    open_mrs = {r["repo"] + "#" + str(r["iid"]): r for r in open_rows}
    all_repos = list(dict.fromkeys(repo_list + [r["repo"] for r in open_rows]))
    iid_repos: dict[int, set[str]] = {}
    open_iids_by_repo: dict[str, set[int]] = {}
    for r in open_rows:
        iid = int(r["iid"])
        open_iids_by_repo.setdefault(r["repo"], set()).add(iid)
        if r["repo"] in repo_list:
            iid_repos.setdefault(iid, set()).add(r["repo"])
    unique_open_iids = {iid: next(iter(s)) for iid, s in iid_repos.items() if len(s) == 1}
    prev_meta = {int(r["item_id"]): dict(r) for r in con.execute("SELECT item_id,wait_kind,wait_ts,wait_shas,decided_note FROM item_meta")}
    with contextlib.closing(sqlite3.connect("file:" + items_db + "?mode=ro", uri=True, timeout=5.0)) as src:
        src.row_factory = sqlite3.Row
        icols = {str(r[1]) for r in src.execute("PRAGMA table_info(items)")}
        upd_expr = "i.updated_at" if "updated_at" in icols else "i.last_activity_at"
        wait_expr = "i.wait_event" if "wait_event" in icols else "NULL"
        rows = list(src.execute(
            "SELECT i.uid,i.number,i.owner_bot_id,i.status,i.title," + upd_expr + " AS updated_at," + wait_expr + " AS wait_event,"
            "e.data AS wait_data,e.created_at AS wait_created_at,GROUP_CONCAT(DISTINCT l.ref) AS refs "
            "FROM items i LEFT JOIN item_events e ON e.id=" + wait_expr + " "
            "LEFT JOIN item_links l ON l.item_uid=i.uid AND l.kind IN ('pr','url') GROUP BY i.uid"
        ))
        for r in rows:
            item_id, status = int(r["number"]), str(r["status"])
            try:
                wd = json.loads(r["wait_data"] or "{}")
            except Exception:
                wd = {}
            wait_note = str(wd.get("note") or "") if isinstance(wd, dict) else ""
            wait_ts, tag = int(r["wait_created_at"] or 0), parse_wait_tag(wait_note)
            wait_kind, wait_until = tag["kind"], tag["until"]
            meta = _item_event_meta(src, str(r["uid"]), status, wait_note)
            latest_event_id, latest_summary = meta["latest_event_id"], meta["summary"]
            blocker, next_step, comments = meta["blocker"], meta["next_step"], meta["comment_texts"]
            linked = extract_item_mrs(
                r["title"] or "", r["refs"] or "", wait_note, all_repos, unique_open_iids,
                open_iids_by_repo=open_iids_by_repo, comments=comments,
            )
            mrs = extract_wait_target_mrs(
                r["title"] or "", r["refs"] or "", wait_note, all_repos, unique_open_iids,
                open_iids_by_repo=open_iids_by_repo,
            )
            pm = prev_meta.get(item_id) or {}
            decided = str(pm.get("decided_note") or "").strip()
            if status == "waiting" and (wait_kind in ("owner_deferred", "external_approval") or decided):
                prev_wait_kind = _normalize_wait_kind(pm.get("wait_kind")) if pm.get("wait_kind") else ""
                same_period = prev_wait_kind == wait_kind and int(pm.get("wait_ts") or 0) == wait_ts
                prev_shas = _parse_shas(pm.get("wait_shas")) if same_period else {}
                shas = {k: str(v) for k, v in prev_shas.items() if k in mrs and str(v or "").strip()}
                for key in mrs:
                    if key in shas:
                        continue
                    mr = open_mrs.get(key)
                    if not mr:
                        continue
                    head_sha, upd_ms = str(mr.get("head_sha") or "").strip(), int(_ts(mr.get("updated_at")) * 1000)
                    if head_sha and wait_ts > 0 and upd_ms > 0 and upd_ms <= wait_ts:
                        shas[key] = head_sha
                wait_vals = (wait_kind, wait_until, wait_ts, json.dumps(shas, ensure_ascii=False, sort_keys=True))
            else:
                wait_vals = ("", "", 0, "{}")
            blob = (r["title"] or "") + " " + (r["refs"] or "")
            con.execute(UPSERT_ITEM, (
                item_id, names.get(str(r["owner_bot_id"]), str(r["owner_bot_id"])[:6]), status, _ws("", blob),
                json.dumps(linked, ensure_ascii=False), int(r["updated_at"] or 0), *wait_vals,
                latest_event_id, latest_summary, blocker, next_step, r["title"] or "", wait_note,
                meta["wait_note_raw"], json.dumps(meta["recent_events"], ensure_ascii=False),
            ))
    mr_to_items: dict[str, set[int]] = {}
    for r in con.execute("SELECT item_id,linked_mrs FROM item_meta"):
        try:
            linked_list = json.loads(str(r["linked_mrs"] or "[]"))
        except Exception:
            linked_list = []
        if not isinstance(linked_list, list):
            continue
        for key in linked_list:
            if isinstance(key, str) and "#" in key:
                mr_to_items.setdefault(key, set()).add(int(r["item_id"]))
    with con:
        for key in open_mrs:
            ids = sorted(mr_to_items.get(key, set()))
            repo, _, num_s = key.rpartition("#")
            try:
                iid = int(num_s)
            except Exception:
                continue
            con.execute("UPDATE mrs SET linked_item_ids=? WHERE repo=? AND iid=?", (json.dumps(ids, ensure_ascii=False), repo, iid))
    return len(rows)


def sync_items_only(db_path: str = DEFAULT_DB, *, items_db: str = DEFAULT_ITEMS_DB) -> dict:
    if not items_db or not os.path.exists(items_db):
        return {"ok": False, "errors": ["items db missing: " + str(items_db)]}
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    with open(db_path + ".lock", "a+", encoding="utf-8") as lfp:
        try:
            fcntl.flock(lfp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped_lock": True, "reason": "lock_held"}
        try:
            with contextlib.closing(_open_db(db_path)) as con:
                with con:
                    items_n = _sync_items(con, items_db)
                track_res = _settle_tracks(con)
            _wl_sync_local(db_path)
            return {
                "ok": True,
                "items_synced": items_n,
                "unclassified_mrs": track_res.get("unclassified_mrs", 0),
                "unclassified_items": track_res.get("unclassified_items", 0),
                "items": track_res.get("items", 0),
                "mrs": track_res.get("mrs", 0),
            }
        finally:
            fcntl.flock(lfp.fileno(), fcntl.LOCK_UN)


def _track_catalog() -> list[dict]:
    out = []
    raw = _CFG.get("track_catalog") or []
    if isinstance(raw, list):
        for x in raw:
            if isinstance(x, dict) and str(x.get("slug") or "").strip():
                out.append({"slug": str(x["slug"]).strip(), "name": str(x.get("name") or x["slug"]).strip()})
    return out


def _track_name_map() -> dict[str, str]:
    return {x["slug"]: x["name"] for x in _track_catalog()}


def _valid_track_slugs() -> set[str]:
    slugs = {x["slug"] for x in _track_catalog()}
    for r in (_CFG.get("track_rules") or []):
        if isinstance(r, dict) and str(r.get("track") or "").strip():
            slugs.add(str(r["track"]).strip())
    return slugs


def _kw_hit(text: str, kw) -> bool:
    k = str(kw or "").strip().lower()
    if not k:
        return False
    hay = str(text or "").lower()
    if re.fullmatch(r"[a-z0-9_]+", k):
        return re.search(r"(?<![a-z0-9_])" + re.escape(k) + r"(?![a-z0-9_])", hay) is not None
    return k in hay


def _rule_positive_hit(rule: dict, hay: str) -> bool:
    kws = rule.get("keywords") or []
    regs = rule.get("regex") or []
    if not kws and not regs:
        return True
    if isinstance(kws, str):
        kws = [kws]
    if isinstance(regs, str):
        regs = [regs]
    for k in kws:
        if _kw_hit(hay, k):
            return True
    for pat in regs:
        try:
            if re.search(str(pat), hay, re.I):
                return True
        except re.error:
            continue
    return False


def _rule_matches(rule: dict, entity_kind: str, repo: str, author: str, hay: str, repo_context: set[str], bot: str = "") -> bool:
    if not isinstance(rule, dict):
        return False
    scope = str(rule.get("scope") or "both").strip().lower()
    if scope not in ("both", entity_kind):
        return False
    bots = rule.get("bots")
    if bots:
        # bots is an item-only selector (matches item_meta.bot case-insensitively).
        if entity_kind != "item":
            return False
        if isinstance(bots, str):
            bots = [bots]
        wanted_bots = {str(x).strip().lower() for x in bots if str(x).strip()}
        if not wanted_bots or str(bot or "").strip().lower() not in wanted_bots:
            return False
    if rule.get("no_repos"):
        # no_repos is an item-only selector: item has no business repo context.
        if entity_kind != "item":
            return False
        if repo_context:
            return False
    repos = rule.get("repos")
    if repos:
        if isinstance(repos, str):
            repos = [repos]
        wanted = {str(x).strip().lower() for x in repos if str(x).strip()}
        if entity_kind == "mr":
            if repo.lower() not in wanted:
                return False
        else:
            ctx = {str(x).strip().lower() for x in repo_context}
            if not (ctx & wanted):
                return False
    author_not = rule.get("author_not")
    if author_not:
        if isinstance(author_not, str):
            author_not = [author_not]
        blocked = {str(x).strip().lower() for x in author_not if str(x).strip()}
        if entity_kind == "mr":
            if not author or author.lower() in blocked:
                return False
    return _rule_positive_hit(rule, hay)


def _classify_item(title: str, wait_note: str, override: str, repo_context: set[str], bot: str = "") -> tuple[str, str]:
    valid = _valid_track_slugs()
    ov = str(override or "").strip()
    if ov and ov in valid:
        return ov, "manual"
    for m in _TAG_TRACK_RE.finditer((title or "") + " " + (wait_note or "")):
        slug = m.group(1).strip()
        if slug in valid:
            return slug, "manual:tag"
    hay = title or ""
    for idx, rule in enumerate(_CFG.get("track_rules") or []):
        if not isinstance(rule, dict):
            continue
        track = str(rule.get("track") or "").strip()
        if not track or track not in valid:
            continue
        if _rule_matches(rule, "item", "", "", hay, repo_context, bot=bot):
            rid = str(rule.get("id") or ("rule" + str(idx))).strip()
            return track, "rule:" + rid
    return "unclassified", "unclassified"


def _classify_mr(mr: dict, item_by_id: dict[int, dict], mr_to_item_ids: dict[str, list[int]]) -> tuple[str, str]:
    valid = _valid_track_slugs()
    ov = str(mr.get("track_override") or "").strip()
    if ov and ov in valid:
        return ov, "manual"
    for m in _TAG_TRACK_RE.finditer(str(mr.get("title") or "")):
        slug = m.group(1).strip()
        if slug in valid:
            return slug, "manual:tag"
    key = str(mr.get("repo") or "") + "#" + str(mr.get("iid"))
    linked_ids = set(mr_to_item_ids.get(key) or [])
    try:
        raw_ids = json.loads(str(mr.get("linked_item_ids") or "[]"))
        if isinstance(raw_ids, list):
            linked_ids.update(int(x) for x in raw_ids if str(x).isdigit())
    except Exception:
        pass
    bot_rank = {"Planner": 0, "Lead": 1, "Utility": 2}
    status_rank = {"working": 0, "waiting": 0, "needs_you": 0, "planned": 1}
    candidates = []
    for iid in linked_ids:
        it = item_by_id.get(iid)
        if not it or str(it.get("status") or "") not in _ITEM_ACTIVE:
            continue
        tr = str(it.get("track") or "").strip()
        if not tr or tr == "unclassified" or tr not in valid:
            continue
        bot = str(it.get("bot") or "")
        wait_target = 0
        try:
            wshas = it.get("wait_shas")
            if isinstance(wshas, str):
                wshas = json.loads(wshas or "{}")
            if isinstance(wshas, dict) and key in wshas:
                wait_target = 1
        except Exception:
            pass
        candidates.append((bot_rank.get(bot, 3), status_rank.get(str(it.get("status") or ""), 2), -wait_target, int(iid), tr))
    if candidates:
        candidates.sort()
        _, _, _, iid, tr = candidates[0]
        return tr, "item:" + str(iid)
    repo = str(mr.get("repo") or "")
    hay = " ".join(x for x in (repo, str(mr.get("source_branch") or ""), str(mr.get("target_branch") or ""), str(mr.get("title") or "")) if x)
    author = str(mr.get("author") or "")
    for idx, rule in enumerate(_CFG.get("track_rules") or []):
        if not isinstance(rule, dict):
            continue
        track = str(rule.get("track") or "").strip()
        if not track or track not in valid:
            continue
        if _rule_matches(rule, "mr", repo, author, hay, {repo}):
            rid = str(rule.get("id") or ("rule" + str(idx))).strip()
            return track, "rule:" + rid
    return "unclassified", "unclassified"


def _settle_tracks(con: sqlite3.Connection) -> dict:
    repo_list = [s["repo"] for s in _specs(None)]
    item_rows = [dict(r) for r in con.execute("SELECT * FROM item_meta")]
    item_by_id = {int(r["item_id"]): r for r in item_rows}
    mr_rows = [dict(r) for r in con.execute("SELECT * FROM mrs")]
    mr_repo_by_key = {str(r["repo"]) + "#" + str(r["iid"]): str(r["repo"]) for r in mr_rows}
    mr_to_item_ids: dict[str, list[int]] = {}
    for it in item_rows:
        iid = int(it["item_id"])
        try:
            linked = json.loads(str(it.get("linked_mrs") or "[]"))
        except Exception:
            linked = []
        if not isinstance(linked, list):
            continue
        for key in linked:
            if isinstance(key, str) and "#" in key:
                mr_to_item_ids.setdefault(key, []).append(iid)
    item_out: dict[int, tuple[str, str]] = {}
    for it in item_rows:
        iid = int(it["item_id"])
        title = str(it.get("title") or "")
        wait_note = str(it.get("wait_note") or "")
        repo_ctx = set(_kw_repos(title, repo_list))
        try:
            linked = json.loads(str(it.get("linked_mrs") or "[]"))
        except Exception:
            linked = []
        if isinstance(linked, list):
            for key in linked:
                if isinstance(key, str) and key in mr_repo_by_key:
                    repo_ctx.add(mr_repo_by_key[key])
        tr, src = _classify_item(title, wait_note, str(it.get("track_override") or ""), repo_ctx, bot=str(it.get("bot") or ""))
        item_out[iid] = (tr, src)
    with con:
        for iid, (tr, src) in item_out.items():
            con.execute("UPDATE item_meta SET track=?,track_source=? WHERE item_id=?", (tr, src, iid))
        for mr in mr_rows:
            key = str(mr.get("repo") or "") + "#" + str(mr.get("iid"))
            linked_ids = mr_to_item_ids.get(key, [])
            # include already-backfilled linked_item_ids too
            try:
                raw_ids = json.loads(str(mr.get("linked_item_ids") or "[]"))
                if isinstance(raw_ids, list):
                    linked_ids = sorted(set(linked_ids) | {int(x) for x in raw_ids if str(x).isdigit()})
            except Exception:
                linked_ids = sorted(set(linked_ids))
            for iid in linked_ids:
                it = item_by_id.get(iid)
                if it:
                    it["track"] = item_out.get(iid, ("unclassified", "unclassified"))[0]
            tr, src = _classify_mr(mr, item_by_id, mr_to_item_ids)
            con.execute("UPDATE mrs SET track=?,track_source=? WHERE repo=? AND iid=?", (tr, src, mr["repo"], mr["iid"]))
    un_mrs = sum(
        1
        for mr in mr_rows
        if str(mr.get("state") or "") == "open"
        and not _is_ancient_torch_mr(mr)
        and _classify_mr(mr, item_by_id, mr_to_item_ids)[0] == "unclassified"
    )
    un_items = sum(1 for iid, (tr, _) in item_out.items() if tr == "unclassified" and str(item_by_id.get(iid, {}).get("status") or "") in _ITEM_ACTIVE)
    return {"unclassified_mrs": un_mrs, "unclassified_items": un_items, "items": len(item_out), "mrs": len(mr_rows)}


def _needs_refresh(row, it: dict, now: int, full: bool, ttl: int, rttl: int, adays: int, attl: int) -> tuple[bool, bool]:
    if full or row is None or int(row["last_synced_at"] or 0) <= 0 or row["state"] != "open":
        return True, False
    if it["updated_at"] != (row["updated_at"] or "") or it["draft"] != int(row["draft"] or 0) or it["title"] != (row["title"] or "") or (it["head_sha"] and it["head_sha"] != (row["head_sha"] or "")):
        return True, False
    elapsed, ci = now - int(row["last_synced_at"] or 0), (row["ci_summary"] or "").lower()
    if "running" in ci or "pending" in ci:
        return elapsed >= rttl, False
    ref_ts = _ts(it["updated_at"] or it["created_at"])
    if ref_ts > 0 and (now - ref_ts) / 86400.0 > adays:
        return elapsed >= attl, elapsed < attl
    return elapsed >= (ttl + (int(it["iid"]) * 37) % min(600, ttl) if ttl > 0 else 0), False


def sync_ledger(db_path: str = DEFAULT_DB, *, items_db: str = DEFAULT_ITEMS_DB, repos: list[str] | None = None, full: bool = False, ttl: int = 3600, running_ttl: int = 300, ancient_days: int = 30, ancient_ttl: int = 86400) -> dict:
    t0, now, specs = time.monotonic(), int(time.time()), _specs(repos)
    if not specs:
        return {"ok": False, "errors": ["no repos configured"]}
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    with open(db_path + ".lock", "a+", encoding="utf-8") as lfp:
        try:
            fcntl.flock(lfp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped_lock": True, "reason": "lock_held"}
        try:
            with contextlib.closing(_open_db(db_path)) as con:
                existing = {(r["repo"], int(r["iid"])): dict(r) for r in con.execute("SELECT * FROM mrs")}
                st = {"open": 0, "skipped": 0, "anc": 0, "ref": 0, "arc": 0}
                errors: list[str] = []
                items_n = 0

                def _sel(s, items, complete):
                    jobs, iids = [], set()
                    for it in items:
                        iids.add(it["iid"])
                        st["open"] += 1
                        need, anc = _needs_refresh(existing.get((s["repo"], it["iid"])), it, now, full, ttl, running_ttl, ancient_days, ancient_ttl)
                        if need:
                            jobs.append((s["repo"], it["iid"], it, s.get("workstream") or "", False))
                        else:
                            st["skipped"] += 1
                            st["anc"] += int(anc)
                    return jobs + ([(rp, iid, r, s.get("workstream") or "", True) for (rp, iid), r in existing.items() if rp == s["repo"] and r["state"] == "open" and iid not in iids] if complete else [])

                def _commit(rp, iid, is_gone, rec, err):
                    if (err or not rec) and is_gone:
                        with con:
                            con.execute("UPDATE mrs SET state='archived',last_synced_at=? WHERE repo=? AND iid=?", (now, rp, iid))
                        st["arc"] += 1
                    elif err or not rec:
                        errors.append("status " + rp + "#" + str(iid) + ": " + str(err))
                    else:
                        if is_gone and rec["state"] == "open":
                            rec["state"] = "archived"
                        if rec["state"] == "merged" and not rec.get("merged_at"):
                            rec["merged_at"] = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        with con:
                            con.execute(UPSERT_MR, tuple(rec[c] for c in MR_COLS) + (int(time.time()), rec["workstream"]))
                        st["arc" if is_gone else "ref"] += 1

                calls, _, fetch_errs, _ = _fetch_batch(specs, _sel, on_status=_commit)
                errors = fetch_errs + errors
                track_res = {}
                try:
                    with con:
                        items_n = _sync_items(con, items_db)
                    track_res = _settle_tracks(con)
                except Exception as e:
                    errors.append("items_sync:" + type(e).__name__ + ":" + str(e))
                res = {
                    "ok": not errors, "mode": "full" if full else "incremental",
                    "wall_s": round(time.monotonic() - t0, 2), "calls": calls, "open_mrs": st["open"],
                    "refreshed": st["ref"], "skipped": st["skipped"], "ancient_skipped": st["anc"],
                    "archived": st["arc"], "items_synced": items_n,
                    "unclassified_mrs": track_res.get("unclassified_mrs", 0),
                    "unclassified_items": track_res.get("unclassified_items", 0),
                    "errors": errors,
                }
                _wl_sync_local(db_path)
                return res
        finally:
            fcntl.flock(lfp.fileno(), fcntl.LOCK_UN)


def shadow_compare(db_path: str = DEFAULT_DB, *, shadow_log: str = DEFAULT_SHADOW, **kw) -> dict:
    inc = sync_ledger(db_path, full=False, **kw)
    if inc.get("skipped_lock") or inc.get("calls", 0) == 0:
        return inc
    with contextlib.closing(_open_db(db_path, ro=True)) as con:
        ledger = {(r["repo"], int(r["iid"])): dict(r) for r in con.execute("SELECT * FROM mrs WHERE state='open'")}
    t0 = time.monotonic()
    full_calls, results, live_errs, listed = _fetch_batch(_specs(kw.get("repos")), lambda s, items, _: [(s["repo"], it["iid"], it, s.get("workstream") or "", False) for it in items])
    full_wall, live = round(time.monotonic() - t0, 2), {}
    for rp, iid, _, rec, err in results:
        if rec and not err:
            live[(rp, iid)] = rec
        else:
            live_errs.append("status " + rp + "#" + str(iid) + ": " + str(err))
    extra = [k for k in sorted(set(ledger) - set(live)) if k[0] in listed]
    mm_list = [
        {"mr": k[0] + "#" + str(k[1]), "field": f, "ledger": ledger[k].get(f) if k in ledger else None, "live": lv.get(f)}
        for k, lv in sorted(live.items()) for f in COMPARE_FIELDS
        if k not in ledger or ledger[k].get(f) != lv.get(f)
    ] + [{"mr": k[0] + "#" + str(k[1]), "field": "extra_open", "ledger": "open", "live": None} for k in extra]
    tf = len(live) * len(COMPARE_FIELDS) + len(extra)
    mm = sum(1 for k, lv in live.items() if k in ledger and all(ledger[k].get(f) == lv.get(f) for f in COMPARE_FIELDS))
    all_errs = inc["errors"] + live_errs
    res = {
        "ok": not all_errs, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "total_mrs": len(live), "matched_mrs": mm,
        "field_match_rate": round(100.0 * (tf - len(mm_list)) / tf, 2) if tf else 100.0,
        "full_calls": full_calls, "incr_calls": inc["calls"],
        "call_reduction_pct": round(100.0 * (1 - inc["calls"] / full_calls), 2) if full_calls else 0.0,
        "full_wall_s": full_wall, "incr_wall_s": inc["wall_s"],
        "wall_reduction_pct": round(100.0 * (1 - inc["wall_s"] / full_wall), 2) if full_wall else 0.0,
        "refreshed": inc["refreshed"], "skipped": inc["skipped"], "ancient_skipped": inc["ancient_skipped"],
        "mismatches": mm_list[:20], "errors": all_errs,
    }
    os.makedirs(os.path.dirname(os.path.abspath(shadow_log)) or ".", exist_ok=True)
    with open(shadow_log, "a", encoding="utf-8") as f:
        f.write(json.dumps(res, ensure_ascii=False) + "\n")
    return res


def _resolve_repo(repo: str) -> str:
    rp = str(repo or "").strip()
    if "/" in rp:
        return rp
    for s in _specs(None):
        if s["repo"].endswith("/" + rp) or rp.lower() in _repo_terms(s["repo"], _repo_cfg_map().get(s["repo"], {})):
            return s["repo"]
    return rp


def ack_ledger(db_path: str = DEFAULT_DB, *, repo: str | None = None, mr: int | None = None, sha: str | None = None, item_id: int | None = None, note: str = "", clear: bool = False) -> dict:
    clean_note = note.strip()
    with contextlib.closing(_open_db(db_path)) as con, con:
        if item_id is not None:
            iid = int(item_id)
            if clear:
                con.execute("UPDATE item_meta SET decided_note='',decided_shas='{}' WHERE item_id=?", (iid,))
                return {"ok": True, "item_id": iid, "decided_note": "", "decided_shas": {}}
            if not clean_note:
                return {"ok": False, "error": "require non-empty --note for --item (or --clear)"}
            shas: dict[str, str] = {}
            row = con.execute("SELECT linked_mrs FROM item_meta WHERE item_id=?", (iid,)).fetchone()
            try:
                linked = json.loads(str(row["linked_mrs"] or "[]")) if row else []
            except Exception:
                linked = []
            for key in (linked if isinstance(linked, list) else []):
                if not isinstance(key, str) or "#" not in key:
                    continue
                rp, _, num = key.rpartition("#")
                try:
                    miid = int(num)
                except Exception:
                    continue
                mr_row = con.execute("SELECT head_sha FROM mrs WHERE repo=? AND iid=? AND state='open'", (rp, miid)).fetchone()
                sha_v = str(mr_row["head_sha"] or "").strip() if mr_row else ""
                if sha_v:
                    shas[key] = sha_v
            con.execute("INSERT INTO item_meta(item_id,decided_note,decided_shas) VALUES(?,?,?) ON CONFLICT(item_id) DO UPDATE SET decided_note=excluded.decided_note,decided_shas=excluded.decided_shas", (iid, clean_note, json.dumps(shas, ensure_ascii=False, sort_keys=True)))
            return {"ok": True, "item_id": iid, "decided_note": clean_note, "decided_shas": shas}
        if not repo or mr is None:
            return {"ok": False, "error": "require --item or (--repo and --mr)"}
        rp = _resolve_repo(repo)
        if clear:
            con.execute("UPDATE mrs SET owner_ack_sha='',decided_note='' WHERE repo=? AND iid=?", (rp, int(mr)))
            return {"ok": True, "repo": rp, "mr": int(mr), "owner_ack_sha": "", "decided_note": ""}
        row = con.execute("SELECT head_sha FROM mrs WHERE repo=? AND iid=?", (rp, int(mr))).fetchone()
        if not row or not row["head_sha"]:
            return {"ok": False, "error": rp + "#" + str(mr) + " not in ledger (or empty head_sha); sync first"}
        cur_sha = str(row["head_sha"])
        ack_sha = cur_sha if (not sha or (len(sha) >= 7 and cur_sha.startswith(sha))) else sha
        con.execute("UPDATE mrs SET owner_ack_sha=?,decided_note=? WHERE repo=? AND iid=?", (ack_sha, clean_note, rp, int(mr)))
        return {"ok": True, "repo": rp, "mr": int(mr), "owner_ack_sha": ack_sha, "decided_note": clean_note}


def tag_override(db_path: str = DEFAULT_DB, *, item_id: int | None = None, repo: str | None = None, mr: int | None = None, track: str | None = None, clear: bool = False) -> dict:
    clean_track = str(track or "").strip()
    if not clear:
        if not clean_track:
            return {"ok": False, "error": "require --track slug or --clear"}
        if clean_track not in _valid_track_slugs():
            return {"ok": False, "error": "unknown track: " + clean_track}
    if item_id is None and (not repo or mr is None):
        return {"ok": False, "error": "require --item or (--repo and --mr)"}
    with contextlib.closing(_open_db(db_path)) as con:
        if item_id is not None:
            iid = int(item_id)
            row = con.execute("SELECT item_id FROM item_meta WHERE item_id=?", (iid,)).fetchone()
            if not row:
                return {"ok": False, "error": "item not in ledger: " + str(iid)}
            with con:
                con.execute("UPDATE item_meta SET track_override=? WHERE item_id=?", ("" if clear else clean_track, iid))
            _settle_tracks(con)
            out = con.execute("SELECT item_id,track,track_source,track_override FROM item_meta WHERE item_id=?", (iid,)).fetchone()
            return {"ok": True, "item_id": iid, "track": out["track"], "track_source": out["track_source"], "track_override": out["track_override"]}
        rp = _resolve_repo(repo or "")
        iid = int(mr)
        row = con.execute("SELECT repo,iid FROM mrs WHERE repo=? AND iid=?", (rp, iid)).fetchone()
        if not row:
            return {"ok": False, "error": "mr not in ledger: " + rp + "#" + str(iid)}
        with con:
            con.execute("UPDATE mrs SET track_override=? WHERE repo=? AND iid=?", ("" if clear else clean_track, rp, iid))
        _settle_tracks(con)
        out = con.execute("SELECT repo,iid,track,track_source,track_override FROM mrs WHERE repo=? AND iid=?", (rp, iid)).fetchone()
        return {"ok": True, "repo": rp, "mr": iid, "track": out["track"], "track_source": out["track_source"], "track_override": out["track_override"]}


def mark_broadcast(db_path: str = DEFAULT_DB, *, manifest_path: str, slot: str | None = None) -> dict:
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": "manifest read failed: " + type(exc).__name__ + ":" + str(exc)}
    if not isinstance(manifest, dict):
        return {"ok": False, "error": "manifest must be JSON object"}
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        return {"ok": False, "error": "manifest.entries must be list"}
    use_slot = str(slot or manifest.get("slot") or "").strip()
    if not use_slot:
        use_slot = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    clean_entries = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            return {"ok": False, "error": "manifest entry " + str(i) + " not object"}
        ek = str(e.get("entity_key") or "").strip()
        kind = str(e.get("entity_kind") or "").strip()
        section = str(e.get("section") or "").strip()
        fp = str(e.get("fingerprint") or "").strip()
        if not (ek and kind and section and fp):
            return {"ok": False, "error": "manifest entry " + str(i) + " missing required field"}
        clean_entries.append((ek, kind, section, fp))
    now_ms = int(time.time() * 1000)
    inserted = updated = changed = 0
    with contextlib.closing(_open_db(db_path)) as con:
        with con:
            for ek, kind, section, fp in clean_entries:
                row = con.execute("SELECT last_fingerprint,shown_count FROM broadcast_seen WHERE entity_key=?", (ek,)).fetchone()
                if row is None:
                    con.execute(
                        "INSERT INTO broadcast_seen(entity_key,entity_kind,section,last_fingerprint,last_shown_slot,last_shown_at,shown_count) VALUES(?,?,?,?,?,?,1)",
                        (ek, kind, section, fp, use_slot, now_ms),
                    )
                    inserted += 1
                else:
                    same = str(row["last_fingerprint"] or "") == fp
                    count = int(row["shown_count"] or 0) + 1 if same else 1
                    if not same:
                        changed += 1
                    con.execute(
                        "UPDATE broadcast_seen SET entity_kind=?,section=?,last_fingerprint=?,last_shown_slot=?,last_shown_at=?,shown_count=? WHERE entity_key=?",
                        (kind, section, fp, use_slot, now_ms, count, ek),
                    )
                    updated += 1
    return {"ok": True, "slot": use_slot, "entries": len(clean_entries), "inserted": inserted, "updated": updated, "changed": changed}


def query_ledger(db_path: str = DEFAULT_DB, *, repo: str | None = None, mr: int | None = None, state: str = "open", workstream: str | None = None, track: str | None = None, include_items: bool = False, unacked: bool = False) -> dict:
    if not os.path.exists(db_path):
        return {"ok": True, "mrs": [], "items": []}
    with contextlib.closing(_open_db(db_path, ro=True)) as con:
        wh = ([("state=?", state)] if state and state != "all" else [])
        if repo:
            wh.append(("repo=?" if "/" in repo else "repo LIKE ?", repo if "/" in repo else "%/" + repo))
        if mr is not None:
            wh.append(("iid=?", int(mr)))
        if workstream:
            wh.append(("workstream=?", workstream))
        if track:
            wh.append(("track=?", track))
        clauses = [c for c, _ in wh] + (["(owner_ack_sha='' OR head_sha='' OR owner_ack_sha!=head_sha)"] if unacked else [])
        sql = "SELECT * FROM mrs" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY repo,iid"
        mrs = [dict(r) for r in con.execute(sql, [v for _, v in wh])]
        iwh = ["status IN ('planned','working','waiting','needs_you')"]
        ivals: list = []
        if workstream:
            iwh.append("workstream=?")
            ivals.append(workstream)
        if track:
            iwh.append("track=?")
            ivals.append(track)
        if unacked:
            iwh.append("decided_note=''")
        items = [dict(r) for r in con.execute("SELECT * FROM item_meta WHERE " + " AND ".join(iwh) + " ORDER BY item_id DESC", ivals)] if include_items else []
        return {"ok": True, "mrs": mrs, "items": items}


def render_md(data: dict) -> str:
    lines = [
        "| Repo | MR | Draft | Author | Merge | Approval | CI | Unres | Ack | WS | Track | Target | Title |",
        "|---|---:|:---:|---|---|---|---|---:|:---:|---|---|---|---|",
    ]
    for r in data["mrs"]:
        lines.append(
            "| " + " | ".join([
                str(r.get("repo", "")).split("/")[-1],
                "!" + str(r.get("iid", "")),
                "Y" if r.get("draft") else "",
                str(r.get("author") or ""),
                str(r.get("merge_status") or ""),
                str(r.get("approval") or "-"),
                str(r.get("ci_summary") or ""),
                str(r.get("unresolved_threads", "")),
                "Y" if r.get("owner_ack_sha") and r.get("owner_ack_sha") == r.get("head_sha") else "",
                str(r.get("workstream") or ""),
                str(r.get("track") or ""),
                str(r.get("target_branch") or ""),
                str(r.get("title") or "").replace("|", "/")[:44],
            ]) + " |"
        )
    if data.get("items"):
        lines += ["", "| Item | Bot | Status | WS | Track | Linked MRs | Latest | Decided |", "|---:|---|---|---|---|---|---|---|"]
        for i in data["items"]:
            lines.append(
                "| " + " | ".join([
                    "#" + str(i.get("item_id", "")),
                    str(i.get("bot") or ""),
                    str(i.get("status") or ""),
                    str(i.get("workstream") or ""),
                    str(i.get("track") or ""),
                    str(i.get("linked_mrs") or ""),
                    str(i.get("latest_summary") or "").replace("|", "/")[:48],
                    str(i.get("decided_note") or "").replace("|", "/")[:32],
                ]) + " |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("sync")
    ps.add_argument("--repo", action="append")
    ps.add_argument("--ttl", type=int, default=3600)
    ps.add_argument("--running-ttl", type=int, default=300)
    ps.add_argument("--ancient-days", type=int, default=30)
    ps.add_argument("--ancient-ttl", type=int, default=86400)
    ps.add_argument("--items-db", default=DEFAULT_ITEMS_DB)
    ps.add_argument("--shadow", action="store_true")
    ps.add_argument("--shadow-log", default=DEFAULT_SHADOW)
    ps.add_argument("--json", action="store_true", dest="as_json")
    g = ps.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true")
    g.add_argument("--incremental", action="store_true")
    psi = sub.add_parser("sync-items")
    psi.add_argument("--items-db", default=DEFAULT_ITEMS_DB)
    psi.add_argument("--json", action="store_true", dest="as_json")
    pa = sub.add_parser("ack")
    pa.add_argument("--repo")
    pa.add_argument("--mr", type=int)
    pa.add_argument("--sha")
    pa.add_argument("--item", type=int)
    pa.add_argument("--note", default="")
    pa.add_argument("--clear", action="store_true")
    pt = sub.add_parser("tag")
    pt.add_argument("--item", type=int)
    pt.add_argument("--repo")
    pt.add_argument("--mr", type=int)
    pt.add_argument("--track")
    pt.add_argument("--clear", action="store_true")
    pm = sub.add_parser("mark-broadcast")
    pm.add_argument("--manifest", required=True)
    pm.add_argument("--slot")
    for n in ("query", "render"):
        p = sub.add_parser(n)
        p.add_argument("--repo")
        p.add_argument("--mr", type=int)
        p.add_argument("--state", default="open")
        p.add_argument("--workstream")
        p.add_argument("--track")
        p.add_argument("--items", action="store_true")
        p.add_argument("--unacked", action="store_true")
        if n == "query":
            gq = p.add_mutually_exclusive_group()
            gq.add_argument("--json", action="store_true", dest="as_json")
            gq.add_argument("--md", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "sync":
        fn = shadow_compare if a.shadow else sync_ledger
        kwargs = {"items_db": a.items_db, "repos": a.repo, "ttl": a.ttl, "running_ttl": a.running_ttl, "ancient_days": a.ancient_days, "ancient_ttl": a.ancient_ttl}
        if a.shadow:
            kwargs["shadow_log"] = a.shadow_log
        else:
            kwargs["full"] = bool(a.full)
        res = fn(a.db, **kwargs)
        if res.get("ok") and not res.get("skipped_lock"):
            _wl_ingest_quick(a.db)
        print(json.dumps(res, ensure_ascii=False, indent=2 if a.shadow else None))
        return 0 if res.get("ok") else 1
    if a.cmd == "sync-items":
        res = sync_items_only(a.db, items_db=a.items_db)
        print(json.dumps(res, ensure_ascii=False, indent=2 if getattr(a, "as_json", False) else None))
        return 0 if res.get("ok") else 1
    if a.cmd == "ack":
        res = ack_ledger(a.db, repo=a.repo, mr=a.mr, sha=a.sha, item_id=a.item, note=a.note, clear=a.clear)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if a.cmd == "tag":
        res = tag_override(a.db, item_id=a.item, repo=a.repo, mr=a.mr, track=a.track, clear=a.clear)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if a.cmd == "mark-broadcast":
        res = mark_broadcast(a.db, manifest_path=a.manifest, slot=a.slot)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    data = query_ledger(a.db, repo=a.repo, mr=a.mr, state=a.state, workstream=a.workstream, track=a.track, include_items=a.items, unacked=a.unacked)
    sys.stdout.write(render_md(data) if (a.cmd == "render" or getattr(a, "md", False)) else json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
