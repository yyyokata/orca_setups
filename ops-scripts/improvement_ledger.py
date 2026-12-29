#!/usr/bin/env python3
"""Improvement ledger SSOT and <=4200B Markdown pack renderer."""
import argparse, contextlib, datetime as dt, fcntl, json, os, pathlib, re, sqlite3, sys, tempfile
CST = dt.timezone(dt.timedelta(hours=8))
STAGES = {"plan": "规划", "code": "编码", "apply": "落地(Apply)", "ab": "效果实测(A/B)", "verified": "已闭环(A/B达标)", "canceled": "已取消"}
NOTES = {"plan": "plan_note", "code": "code_note", "apply": "apply_note", "ab": "apply_note", "verified": "apply_note", "canceled": "apply_note"}
CLOSED = ("verified", "canceled")
FIELDS = ("title", "item_id", "stage", "plan_note", "code_note", "apply_note", "ab_metrics", "next_check")
DEFAULT_MAX_BYTES = 4200
WIDTHS = ((28, None, 22), (24, None, 18), (24, 280, 18), (22, 220, 16), (20, 170, 14), (18, 130, 12), (16, 96, 12), (14, 68, 10))
JSON_PATH = os.environ.get("IMPROVEMENT_LEDGER_JSON") or os.path.expanduser("~/.orca/state/improvement_ledger.json")
PACK_PATH = os.environ.get("IMPROVEMENT_LEDGER_PACK") or os.path.expanduser("~/.orca/state/improvement_ledger_pack.md")
ITEMS_DB_PATH = os.environ.get("IMPROVEMENT_LEDGER_ITEMS_DB") or os.path.expanduser("~/.orca/bot-items.sqlite")
MR_LEDGER_DB_PATH = os.environ.get("ORCA_MR_LEDGER_DB") or os.path.expanduser("~/.orca/state/mr_item_ledger.sqlite")
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T\s]+(\d{2}:\d{2})"); MMDD_RE = re.compile(r"(?<!\d)(\d{2}-\d{2})\s+(\d{2}:\d{2})")
TIME_RE = re.compile(r"(?<![\d:+\-])(\d{2}):(\d{2})(?![\d:])"); DEPLOY_RE = re.compile(r"已上线|原子上线|原子部署|已部署|SHADOW|Shadow|Enforce|ENFORCE"); FREEZE_RE = re.compile(r"冻结|暂停|重启后|等待重启")
UNTIL_RE = re.compile(r"(?i)\b(?:until|check|sla|by)\s*[:=]\s*(?:\d{4}-)?(\d{2}-\d{2})[T\s]+(\d{2}:\d{2})"); SINCE_RE = re.compile(r"(?i)\bsince\s*[:=]\s*[^\s|\]]+")
# 语义实盘真伪由Planner/Owner 复审裁决并通过 --reviewed-by 落库，脚本仅守结构门禁。
PAIRED_AB_RE = re.compile(r"(?:->|→|\bvs\.?\b|对比|较基线|较改前|A\([^)]*\).*B\()", re.I)
PENDING_RE = re.compile(r"待(?:[\+\d]|实盘|复核|验|观察|首跑|今晚|Planner)|回溯中|验收中")
ALLOWED_REVIEWERS = frozenset({"Planner", "planner", "owner"})

def parse_ts(v):
    try: t = dt.datetime.fromisoformat(str(v or "")); return (t if t.tzinfo else t.replace(tzinfo=CST)).astimezone(CST)
    except Exception: return None
def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"(?<!\w)#\d+", "", str(t or "")).replace("|", "/")).strip()
def validate_write(a, stage, ab, it=None):
    if stage in ("ab", "verified") and (a.cmd == "add" or a.stage is not None or a.ab_metrics is not None):
        s = clean(ab)
        if not s or not PAIRED_AB_RE.search(s): raise ValueError(f"cannot set stage={stage} (missing_paired_ab): ab_metrics requires paired A->B contrast")
        if stage == "verified" and PENDING_RE.search(s): raise ValueError("cannot set stage=verified (pending_or_unmet): ab_metrics contains pending/unmet marker")
    if stage == "verified" and (a.cmd == "add" or a.stage == "verified" or a.reviewed_by is not None):
        rb = clean(a.reviewed_by if a.reviewed_by is not None else (it or {}).get("reviewed_by"))
        if rb.lower() not in ALLOWED_REVIEWERS: raise ValueError("verified requires --reviewed-by in {Planner, Planner, Owner}")
def cut(t, n):
    raw = t.encode("utf-8")
    if len(raw) <= n: return t
    if n < 3: return raw[:max(0, n)].decode("utf-8", "ignore")
    return raw[:n - 3].decode("utf-8", "ignore") + "…"
AB_SEP_RES = (re.compile(r"\s*(?:→|->)\s*(?=B\s*[\(:：])"), re.compile(r"\s+(?:→|->)\s+"), re.compile(r"(?:→|->)"))
def cut_ab(t, n):
    raw = t.encode("utf-8")
    if len(raw) <= n: return t
    if n >= len(" → ".encode("utf-8")) + 8:
        for rx in AB_SEP_RES:
            m = rx.search(t)
            if not m: continue
            left, right = t[:m.start()], t[m.end():]
            if left and right:
                sep = " → "; avail = n - len(sep.encode("utf-8"))
                lb, rb = len(left.encode("utf-8")), len(right.encode("utf-8"))
                la = min(lb, avail // 2); rb_cap = min(rb, avail - la); la = min(lb, avail - rb_cap)
                return cut(left, la) + sep + cut(right, rb_cap)
            break
    return cut(t, n)
def write_atomic(path, text):
    parent = os.path.dirname(os.path.abspath(path)) or "."; os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh: fh.write(text); fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, 0o644); os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
def load_json(path):
    if not os.path.isfile(path): return {"updated_at": "", "items": []}
    with open(path, encoding="utf-8") as fh: data = json.load(fh)
    data = {"updated_at": "", "items": data} if isinstance(data, list) else dict(data)
    return dict(data, items=data.setdefault("items", []))
def ms_ts(v):
    try: return dt.datetime.fromtimestamp(int(v) / 1000, CST)
    except Exception: return None
def iid(it):
    v = str(it.get("item_id") if it.get("item_id") is not None else "").strip(); return int(v) if re.fullmatch(r"[0-9]+", v) else None
def _ok(hm): h, m = hm.split(":"); return 0 <= int(h) <= 23 and 0 <= int(m) <= 59
def extract_window(text, ref=None, roll_midnight=False):
    s = str(text or "")
    if (m := UNTIL_RE.search(s)) and _ok(m.group(2)): return f"{m.group(1)} {m.group(2)}"
    s = SINCE_RE.sub("", s)
    for rx, fmt in ((DATE_RE, lambda x: f"{x.group(2)}-{x.group(3)} {x.group(4)}"), (MMDD_RE, lambda x: f"{x.group(1)} {x.group(2)}")):
        if (m := rx.search(s)) and _ok(fmt(m).split()[1]): return fmt(m)
    if ref is not None and (m := next((x for x in TIME_RE.finditer(s) if _ok(f"{x.group(1)}:{x.group(2)}")), None)):
        c = ref.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        return (c + dt.timedelta(days=1) if roll_midnight and c < ref - dt.timedelta(minutes=30) else c).strftime("%m-%d %H:%M")
    return None
def win_ts(w, now):
    ts = [x for y in (now.year - 1, now.year, now.year + 1) if w and (x := parse_ts(f"{y}-{w.replace(' ', 'T')}"))]
    return min(ts, key=lambda x: abs((x - now).total_seconds()), default=None)
def load_item_states(item_ids, items_db, ledger_db):
    if not (ids := sorted({int(i) for i in item_ids if i is not None})): return {}, os.path.isfile(items_db) or os.path.isfile(ledger_db)
    q = ",".join("?" * len(ids)); out = {}
    for db, sql in ((items_db, f"SELECT i.number, i.status, i.updated_at, i.closed_at, i.close_note, e.data FROM items i LEFT JOIN item_events e ON e.id = i.wait_event WHERE i.number IN ({q})"),
                     (ledger_db, f"SELECT item_id, status, updated_at, NULL, decided_note, wait_until FROM item_meta WHERE item_id IN ({q})")):
        if not os.path.isfile(db): continue
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)) as con: rows = con.execute(sql, ids).fetchall()
        except Exception: continue
        for num, status, upd, cls, cnote, extra in rows:
            try: note = str(json.loads(extra).get("note", "")) if db == items_db and extra else ""
            except Exception: note = ""
            out[int(num)] = {"status": str(status or ""), "updated_at": upd, "closed_at": cls, "close_note": str(cnote or ""), "wait_note": note, "wait_until": "" if db == items_db else str(extra or "")}
        return out, True
    return {}, False
def render(data, out, max_bytes=DEFAULT_MAX_BYTES, stale_ids=None):
    items = data.get("items") or []
    if any(it.get("stage") not in STAGES for it in items): raise ValueError(f"invalid stage: {[it.get('stage') for it in items if it.get('stage') not in STAGES]}")
    now = dt.datetime.now(CST); ts = lambda it: parse_ts(it.get("updated_at")); stamps = [t for t in map(ts, items) if t]; latest = max(stamps) if stamps else now
    active = [i for i in items if i["stage"] not in CLOSED]; ver = sorted([i for i in items if i["stage"] in CLOSED], key=lambda i: ts(i) or dt.datetime(1970, 1, 1, tzinfo=CST), reverse=True)
    recent = [i for i in ver if ts(i) and (now - ts(i)) <= dt.timedelta(hours=48)]
    def build(act, vis, w):
        lines = [f"> 更新: {latest.strftime('%Y-%m-%d %H:%M')} (+08:00)", "| 改进项 | 当前阶段 | 关键进展 / A/B 实测指标 | 下一步 |", "|---|---|---|---|"]
        for it in act + vis:
            st = it["stage"]; m = clean(it.get("ab_metrics")) or clean(it.get(NOTES[st]) or it.get("apply_note") or it.get("code_note") or it.get("plan_note"))
            c = [clean(it.get("title")), STAGES[st], m, clean(it.get("next_check")) or "-"]
            if w: c = [cut(c[0], w[0]), c[1], c[2] if w[1] is None else cut_ab(c[2], w[1]), cut(c[3], w[2])]
            lines.append("| " + " | ".join(c) + " |")
        ha, hv = len(active) - len(act), len(ver) - len(vis)
        lines += [f"> 另 {ha} 项活跃 / {hv} 项已闭环(略)"] if ha else ([f"> 另 {hv} 项已闭环(略)"] if hv else [])
        if stale_ids: lines.append(f"> ⚠️ {len(stale_ids)}项滞后待刷新(id:{','.join(map(str, stale_ids))})")
        return "\n".join(lines) + "\n"
    def fit(a, v, w): raw = build(a, v, w); return raw if len(raw.encode("utf-8")) <= max_bytes else None
    cands = [(active, recent, None), (active, recent[:3], None)]
    cands += [(active, recent[:3], w) for w in WIDTHS[:4]]
    cands += [(active, recent[:vk], w) for vk in (2, 1, 0) for w in WIDTHS[:4]]
    cands += [(active, recent[:vk], w) for w in WIDTHS[4:] for vk in (3, 2, 1, 0)]
    raw = next((r for a, v, w in cands if (r := fit(a, v, w))), None)
    if not raw:
        raw = next((r for k in range(1, len(active) + 1) if (r := fit(active[:len(active) - k], [], WIDTHS[-1]))), None)
    if not raw: raw = build([], [], WIDTHS[-1])
    if len(raw.encode("utf-8")) > max_bytes: raw = raw.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    raw_b = raw.encode("utf-8"); same = os.path.isfile(out) and pathlib.Path(out).read_bytes() == raw_b
    if not same: write_atomic(out, raw)
    return {"ok": True, "out": out, "bytes": len(raw_b), "total": len(items), "active": len(active), "verified": len(ver)}
def cmd_list(a):
    for it in [i for i in load_json(a.json)["items"] if not a.stage or i.get("stage") == a.stage]:
        if it.get("stage") not in STAGES: raise ValueError(f"invalid stage: {it.get('stage')!r}")
        print(" | ".join("" if it.get(k) is None else str(it.get(k)) for k in ("id", "stage", "item_id", "title", "ab_metrics", "next_check")))
def cmd_sync(a):
    os.makedirs(os.path.dirname(os.path.abspath(a.json)) or ".", exist_ok=True)
    with open(a.json + ".lock", "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = load_json(a.json); items = data["items"]; now = dt.datetime.now(CST); changed, closed, active, stale = False, [], [], []
        states, db_ok = load_item_states([iid(it) for it in items if it.get("stage") not in CLOSED], a.items_db, a.ledger_db)
        for it in items if db_ok else []:
            row = states.get(iid(it))
            if it.get("stage") in CLOSED or not row: continue
            st = row["status"]; entry = parse_ts(it.get("updated_at")); upd = ms_ts(row.get("updated_at")); cts = ms_ts(row.get("closed_at")) or upd
            if st == "done" and cts and (entry is None or cts > entry) and it.get("stage") in ("apply", "ab"): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "done_needs_review"})
            elif st == "canceled" and cts and (entry is None or cts > entry) and it.get("stage") != "plan": it["stage"] = "canceled"; it["next_check"] = "已取消"; it["updated_at"] = cts.isoformat(timespec="seconds"); closed.append(it.get("id")); changed = True
            elif st == "waiting" and upd and (entry is None or upd > entry):
                note = row.get("wait_note") or ""; win = extract_window(note, ref=upd, roll_midnight=True) or extract_window(row.get("wait_until") or "", ref=upd, roll_midnight=True); touched = False
                if win and extract_window(it.get("next_check"), ref=entry, roll_midnight=False) != win: it["next_check"] = f"{win}验收"; touched = True
                if it.get("stage") == "code" and DEPLOY_RE.search(note) and not FREEZE_RE.search(note): it["stage"] = "apply"; touched = True
                if touched: it["updated_at"] = upd.isoformat(timespec="seconds"); active.append(it.get("id")); changed = True
            elif st == "working" and upd and (entry is None or upd > entry) and it.get("stage") in ("apply", "ab"):
                wt = win_ts(extract_window(it.get("next_check"), ref=entry, roll_midnight=False), now)
                if wt and (now - wt) > dt.timedelta(minutes=30): it["next_check"] = "验收/推进中"; it["updated_at"] = upd.isoformat(timespec="seconds"); active.append(it.get("id")); changed = True
        seen = {s["id"] for s in stale}
        for it in [x for x in items if x.get("stage") not in CLOSED and x.get("id") not in seen]:
            row = states.get(iid(it)); upd = ms_ts(row.get("updated_at")) if row else None; entry = parse_ts(it.get("updated_at")); st = row["status"] if row else ""; cts = (ms_ts(row.get("closed_at")) or upd) if row else None
            mismatch = row and cts and (entry is None or cts > entry) and ((st == "done" and it["stage"] in ("plan", "code")) or (st == "canceled" and it["stage"] == "plan"))
            wt = win_ts(extract_window(it.get("next_check"), ref=entry, roll_midnight=False), now)
            if mismatch: stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "item_closed_mismatch"})
            elif wt and (now - wt) > dt.timedelta(minutes=30): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "next_check_overdue"})
            elif upd and st not in ("done", "canceled") and (entry is None or upd > entry + dt.timedelta(seconds=600)): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "item_newer"})
        if changed: data["updated_at"] = now.isoformat(timespec="seconds"); write_atomic(a.json, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        res = render(data, a.out, a.max_bytes, stale_ids=[s["id"] for s in stale])
        return {"ok": True, "changed": changed, "synced_closed": closed, "synced_active": active, "stale": stale, "bytes": res["bytes"], "total": res["total"], "active": res["active"], "verified": res["verified"], "db_available": db_ok}
def main():
    common = argparse.ArgumentParser(add_help=False)
    for k, dv in (("--json", JSON_PATH), ("--out", PACK_PATH), ("--max-bytes", DEFAULT_MAX_BYTES)): common.add_argument(k, default=dv, type=int if k == "--max-bytes" else str)
    p = argparse.ArgumentParser(); sp = p.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("render", parents=[common]); l = sp.add_parser("list", parents=[common]); l.add_argument("--stage", choices=tuple(STAGES))
    s = sp.add_parser("sync", parents=[common]); s.add_argument("--items-db", default=ITEMS_DB_PATH); s.add_argument("--ledger-db", default=MR_LEDGER_DB_PATH)
    for name in ("set", "add"):
        q = sp.add_parser(name, parents=[common]); q.add_argument("--item-id", dest="item_id"); q.add_argument("--stage", choices=tuple(STAGES), default=None if name == "set" else "plan")
        if name == "set": q.add_argument("id", type=int); q.add_argument("--title")
        else: q.add_argument("--title", required=True); q.add_argument("--id", type=int)
        for f in FIELDS[3:]: q.add_argument("--" + f.replace("_", "-"), dest=f)
        q.add_argument("--reviewed-by")
    a = p.parse_args()
    try:
        if a.cmd == "sync": print(json.dumps(cmd_sync(a), ensure_ascii=False)); return 0
        if a.cmd == "render": print(json.dumps(render(load_json(a.json), a.out, a.max_bytes), ensure_ascii=False)); return 0
        if a.cmd == "list": cmd_list(a); return 0
        os.makedirs(os.path.dirname(os.path.abspath(a.json)) or ".", exist_ok=True)
        with open(a.json + ".lock", "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = load_json(a.json); items = data["items"]; now_iso = dt.datetime.now(CST).isoformat(timespec="seconds")
            if a.cmd == "add":
                ids = [int(i["id"]) for i in items]; nid = a.id if a.id is not None else (max(ids) + 1 if ids else 1)
                if nid in ids: raise ValueError(f"duplicate id: {nid}")
                validate_write(a, a.stage, a.ab_metrics or "")
                items.append({"id": nid, "title": a.title, "item_id": a.item_id, "stage": a.stage, "plan_note": a.plan_note or "", "code_note": a.code_note or "", "apply_note": a.apply_note or "", "ab_metrics": a.ab_metrics or "", "next_check": a.next_check or "", "updated_at": now_iso, "reviewed_by": clean(a.reviewed_by or "")})
            else:
                it = next((i for i in items if int(i.get("id", -1)) == a.id), None)
                if it is None: raise ValueError(f"id not found: {a.id}")
                validate_write(a, a.stage if a.stage is not None else it.get("stage"), a.ab_metrics if a.ab_metrics is not None else it.get("ab_metrics"), it)
                for f in FIELDS:
                    if getattr(a, f, None) is not None: it[f] = getattr(a, f)
                if a.reviewed_by is not None: it["reviewed_by"] = clean(a.reviewed_by)
                it["updated_at"] = now_iso
            data["updated_at"] = now_iso
            write_atomic(a.json, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps(render(data, a.out, a.max_bytes), ensure_ascii=False)); return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: {exc}\n"); return 1

if __name__ == "__main__":
    sys.exit(main())
