#!/usr/bin/env python3
"""Improvement ledger SSOT and <=1800B Markdown pack renderer."""
import argparse, datetime as dt, fcntl, json, os, re, sys, tempfile
CST = dt.timezone(dt.timedelta(hours=8))
STAGES = {"plan": "规划", "code": "编码", "apply": "落地(Apply)", "ab": "效果实测(A/B)", "verified": "已闭环(A/B达标)"}
NOTES = {"plan": "plan_note", "code": "code_note", "apply": "apply_note", "ab": "apply_note", "verified": "apply_note"}
FIELDS = ("title", "item_id", "stage", "plan_note", "code_note", "apply_note", "ab_metrics", "next_check")
WIDTHS = ((30, 42, 20), (26, 34, 16), (22, 28, 14), (18, 22, 12), (14, 18, 10))
JSON_PATH = os.environ.get("IMPROVEMENT_LEDGER_JSON") or os.path.expanduser("~/.orca/state/improvement_ledger.json")
PACK_PATH = os.environ.get("IMPROVEMENT_LEDGER_PACK") or os.path.expanduser("~/.orca/state/improvement_ledger_pack.md")

def parse_ts(v):
    try: t = dt.datetime.fromisoformat(str(v or "")); return (t if t.tzinfo else t.replace(tzinfo=CST)).astimezone(CST)
    except Exception: return None
def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"(?<!\w)#\d+", "", str(t or "")).replace("|", "/")).strip()
def cut(t, n):
    raw = t.encode("utf-8"); return t if len(raw) <= n else raw[:max(0, n - 3)].decode("utf-8", "ignore") + "…"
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
def render(data, out, max_bytes=1800):
    items = data.get("items") or []
    if any(it.get("stage") not in STAGES for it in items): raise ValueError(f"invalid stage: {[it.get('stage') for it in items if it.get('stage') not in STAGES]}")
    now = dt.datetime.now(CST); ts = lambda it: parse_ts(it.get("updated_at")); stamps = [t for t in map(ts, items) if t]; latest = max(stamps) if stamps else now
    active = [i for i in items if i["stage"] != "verified"]; ver = sorted([i for i in items if i["stage"] == "verified"], key=lambda i: ts(i) or dt.datetime(1970, 1, 1, tzinfo=CST), reverse=True)
    recent = [i for i in ver if ts(i) and (now - ts(i)) <= dt.timedelta(hours=48)]
    def build(act, vis, w):
        lines = [f"> 更新: {latest.strftime('%Y-%m-%d %H:%M')} (+08:00)", "| 改进项 | 当前阶段 | 关键进展 / A/B 实测指标 | 下一步 |", "|---|---|---|---|"]
        for it in act + vis:
            st = it["stage"]; m = clean(it.get("ab_metrics")) or clean(it.get(NOTES[st]) or it.get("apply_note") or it.get("code_note") or it.get("plan_note"))
            c = [clean(it.get("title")), STAGES[st], m, clean(it.get("next_check")) or "-"]
            if w: c = [cut(c[0], w[0]), c[1], cut(c[2], w[1]), cut(c[3], w[2])]
            lines.append("| " + " | ".join(c) + " |")
        ha, hv = len(active) - len(act), len(ver) - len(vis)
        lines += [f"> 另 {ha} 项活跃 / {hv} 项已闭环(略)"] if ha else ([f"> 另 {hv} 项已闭环(略)"] if hv else [])
        return "\n".join(lines) + "\n"
    def fit(a, v, w): raw = build(a, v, w); return raw if len(raw.encode("utf-8")) <= max_bytes else None
    cands = [(active, recent, None), (active, recent[:3], None)] + [(active, recent[:3], w) for w in WIDTHS] + [(active, recent[:vk], WIDTHS[-1]) for vk in (2, 1, 0)]
    raw = next((r for a, v, w in cands if (r := fit(a, v, w))), None)
    if not raw:
        raw = next((r for k in range(1, len(active) + 1) if (r := fit(active[:len(active) - k], [], WIDTHS[-1]))), None)
    if not raw: raw = build([], [], WIDTHS[-1])
    if len(raw.encode("utf-8")) > max_bytes: raw = raw.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    write_atomic(out, raw)
    return {"ok": True, "out": out, "bytes": len(raw.encode("utf-8")), "total": len(items), "active": len(active), "verified": len(ver)}
def cmd_list(a):
    for it in [i for i in load_json(a.json)["items"] if not a.stage or i.get("stage") == a.stage]:
        if it.get("stage") not in STAGES: raise ValueError(f"invalid stage: {it.get('stage')!r}")
        print(" | ".join("" if it.get(k) is None else str(it.get(k)) for k in ("id", "stage", "item_id", "title", "ab_metrics", "next_check")))
def main():
    common = argparse.ArgumentParser(add_help=False)
    for k, dv in (("--json", JSON_PATH), ("--out", PACK_PATH), ("--max-bytes", 1800)): common.add_argument(k, default=dv, type=int if k == "--max-bytes" else str)
    p = argparse.ArgumentParser(); sp = p.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("render", parents=[common]); l = sp.add_parser("list", parents=[common]); l.add_argument("--stage", choices=tuple(STAGES))
    for name in ("set", "add"):
        q = sp.add_parser(name, parents=[common]); q.add_argument("--item-id", dest="item_id"); q.add_argument("--stage", choices=tuple(STAGES), default=None if name == "set" else "plan")
        if name == "set": q.add_argument("id", type=int); q.add_argument("--title")
        else: q.add_argument("--title", required=True); q.add_argument("--id", type=int)
        for f in FIELDS[3:]: q.add_argument("--" + f.replace("_", "-"), dest=f)
    a = p.parse_args()
    try:
        if a.cmd == "render": print(json.dumps(render(load_json(a.json), a.out, a.max_bytes), ensure_ascii=False)); return 0
        if a.cmd == "list": cmd_list(a); return 0
        os.makedirs(os.path.dirname(os.path.abspath(a.json)) or ".", exist_ok=True)
        with open(a.json + ".lock", "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = load_json(a.json); items = data["items"]; now_iso = dt.datetime.now(CST).isoformat(timespec="seconds")
            if a.cmd == "add":
                ids = [int(i["id"]) for i in items]; nid = a.id if a.id is not None else (max(ids) + 1 if ids else 1)
                if nid in ids: raise ValueError(f"duplicate id: {nid}")
                items.append({"id": nid, "title": a.title, "item_id": a.item_id, "stage": a.stage, "plan_note": a.plan_note or "", "code_note": a.code_note or "", "apply_note": a.apply_note or "", "ab_metrics": a.ab_metrics or "", "next_check": a.next_check or "", "updated_at": now_iso})
            else:
                it = next((i for i in items if int(i.get("id", -1)) == a.id), None)
                if it is None: raise ValueError(f"id not found: {a.id}")
                for f in FIELDS:
                    if getattr(a, f, None) is not None: it[f] = getattr(a, f)
                it["updated_at"] = now_iso
            data["updated_at"] = now_iso
            write_atomic(a.json, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps(render(data, a.out, a.max_bytes), ensure_ascii=False)); return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: {exc}\n"); return 1

if __name__ == "__main__":
    sys.exit(main())
