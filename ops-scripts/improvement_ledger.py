#!/usr/bin/env python3
"""Improvement ledger SSOT and <=12000B Markdown pack renderer."""
import argparse, contextlib, datetime as dt, fcntl, json, os, pathlib, re, sqlite3, sys, tempfile
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import work_ledger_client as wlc
CST = dt.timezone(dt.timedelta(hours=8))
STAGES = {"plan": "规划", "code": "编码", "apply": "落地(Apply)", "ab": "效果实测(A/B)", "verified": "已闭环(A/B达标)", "canceled": "已取消"}
NOTES = {"plan": "plan_note", "code": "code_note", "apply": "apply_note", "ab": "apply_note", "verified": "apply_note", "canceled": "apply_note"}
CLOSED = ("verified", "canceled")
FIELDS = ("title", "item_id", "stage", "plan_note", "code_note", "apply_note", "ab_metrics", "next_check")
DEFAULT_MAX_BYTES = 12000
# (title_bytes, progress_bytes, ab_bytes, next_bytes); first tier is lossless, tightest floors: 60/120/120/56.
WIDTHS = ((None, None, None, None), (240, 600, 600, 120), (180, 420, 420, 96), (120, 260, 260, 72), (80, 160, 160, 60), (60, 120, 120, 56))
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


def _wl_sync_improvement(it: dict, *, json_path: str | None = None):
    try:
        rec_id = it.get("id")
        item_id = it.get("item_id")
        if item_id is None or str(item_id).strip() == "":
            sys.stderr.write(f"improvement_ledger: work_ledger sync skipped (no item_id) id={rec_id}\n")
            wlc.emit_telemetry("improvement_ledger", "work_ledger_improvement_sync", "skipped", "no_item_id", improvement_id=rec_id)
            return None
        wl_db = wlc.resolve_db_path(local_state=json_path, default_local=JSON_PATH)
        if not wl_db or not os.path.isfile(wl_db):
            return None
        wl = wlc.load_work_ledger(_SCRIPT_DIR)
        if wl is None:
            raise RuntimeError("work_ledger_unavailable")
        conn = wl.connect(wl_db, writable=True)
        try:
            issue = wl._resolve_issue_by_item(conn, item_id)
            if issue is None:
                sys.stderr.write(f"improvement_ledger: work_ledger sync skipped (item_id={item_id} has no issue) id={rec_id}\n")
                wlc.emit_telemetry("improvement_ledger", "work_ledger_improvement_sync", "skipped", "item_not_found", improvement_id=rec_id, item_id=item_id)
                return None
            stage = str(it.get("stage") or "plan")
            status = {"plan": "pending", "code": "in_progress", "apply": "in_progress",
                      "ab": "in_progress", "verified": "passed", "canceled": "waived"}.get(stage, "pending")
            title = clean(it.get("title") or "")[:120] or f"improvement {rec_id}"
            ab_raw = clean(it.get("ab_metrics") or "")
            base_a, meas_b = split_ab_metrics(ab_raw) if ab_raw else ("", "")
            now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            evidence_ref = f"improvement:{rec_id}:stage={stage}"
            ev_pat = f"improvement:{rec_id}:%"
            existing = conn.execute("SELECT * FROM acceptances WHERE issue_id=? AND kind='ab_eval' AND (evidence_ref LIKE ? OR title LIKE ?) ORDER BY id LIMIT 1",
                                    (issue["id"], ev_pat, f"[improvement:{rec_id}]%")).fetchone()
            updated_at = it.get("updated_at") or ""
            if not updated_at and existing is not None:
                try:
                    updated_at = json.loads(existing["metrics_json"] or "{}").get("updated_at") or ""
                except Exception:
                    updated_at = ""
            metrics = json.dumps({"improvement_id": rec_id, "stage": stage, "item_id": item_id,
                                  "title": title, "ab_metrics": ab_raw, "next_check": clean(it.get("next_check") or ""),
                                  "updated_at": updated_at or now}, ensure_ascii=False, sort_keys=True)
            verified_at = None
            if status == "passed":
                if existing is not None and existing["verified_at"]:
                    verified_at = existing["verified_at"]
                else:
                    verified_at = it.get("closed_at") or now
            fields = {"status": status, "title": f"[improvement:{rec_id}] {title}", "criteria": f"improvement stage={stage}",
                      "baseline_a": base_a or None, "measured_b": meas_b or None, "metrics_json": metrics,
                      "evidence_ref": evidence_ref, "verified_at": verified_at}
            if existing is not None:
                if all(existing[k] == v for k, v in fields.items()):
                    out = {"recorded": False, "reason": "duplicate_noop_same_state", "anchor_level": "L1",
                           "entity_key": f"acceptance:{existing['id']}", "status": status, "target_tables": []}
                    wlc.emit_telemetry("improvement_ledger", "work_ledger_improvement_sync", "ok", out["reason"],
                                       improvement_id=rec_id, item_id=item_id, issue_id=issue["id"], stage=stage, acceptance_status=status)
                    out.update({"issue_id": issue["id"], "item_id": item_id, "stage": stage,
                                "acceptance_status": status, "improvement_id": rec_id, "acceptance_id": existing["id"]})
                    return out
                res = wl.record_acceptance_update(conn, existing["id"], source_channel="c4", **fields)
                ok = bool(res.get("recorded"))
                reason = res.get("reason") or ""
                out = dict(res)
                acc_id = existing["id"]
            else:
                row = wl.acceptance_add(conn, "ab_eval", fields["title"], issue_id=issue["id"], criteria=fields["criteria"],
                                        status=status, required=1, baseline_a=fields["baseline_a"], measured_b=fields["measured_b"],
                                        metrics_json=metrics, evidence_ref=evidence_ref, verified_at=verified_at)
                acc_id = row.get("id") if isinstance(row, dict) else None
                ok = bool(acc_id)
                reason = "" if ok else "acceptance_add_failed"
                out = {"recorded": ok, "reason": reason or None, "anchor_level": "L1",
                       "entity_key": f"acceptance:{acc_id}" if acc_id else None,
                       "status": row.get("status") if isinstance(row, dict) else None,
                       "target_tables": ["acceptances"] if ok else []}
            wlc.emit_telemetry("improvement_ledger", "work_ledger_improvement_sync", "ok" if ok else "error", reason,
                               improvement_id=rec_id, item_id=item_id, issue_id=issue["id"], stage=stage, acceptance_status=status)
            out.update({"issue_id": issue["id"], "item_id": item_id, "stage": stage,
                        "acceptance_status": status, "improvement_id": rec_id, "acceptance_id": acc_id})
            return out
        finally:
            conn.close()
    except Exception as exc:
        sys.stderr.write(f"improvement_ledger: work_ledger sync failed id={it.get('id')}: {type(exc).__name__}: {exc}\n")
        wlc.emit_telemetry("improvement_ledger", "work_ledger_improvement_sync", "error", type(exc).__name__ + ":" + str(exc)[:160], improvement_id=it.get("id"))
        return None

def parse_ts(v):
    try: t = dt.datetime.fromisoformat(str(v or "")); return (t if t.tzinfo else t.replace(tzinfo=CST)).astimezone(CST)
    except Exception: return None
def close_ts(it):
    return parse_ts(it.get("closed_at")) or parse_ts(it.get("updated_at"))
_KEEP_TOKEN_RE = re.compile(r"https?://[^\s)\]|]+|[A-Za-z0-9_.-]+!\d+(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])!\d+(?![A-Za-z0-9_])|(?i:(?<![A-Za-z])(?:issue|pr|mr)\s*#\d+(?:\s*/\s*#\d+)*)")
_INTERNAL_ID_RES = (
    re.compile(r"[（(]\s*Item\s*#?\d+\s*[）)]", re.I),
    re.compile(r"见\s*Item\s*#?\d+", re.I),
    re.compile(r"(?i)(?<![A-Za-z0-9_./\\-])Item\s*#?\d+(?![A-Za-z0-9_]|[._\\-][A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])id\s*[:=：]\s*\d+", re.I),
    re.compile(r"(?<![A-Za-z0-9_])#\s*\d+(?!\d)"),
)
def _strip_internal_ids(s):
    parts, pos = [], 0
    for m in _KEEP_TOKEN_RE.finditer(s):
        seg = s[pos:m.start()]
        for rx in _INTERNAL_ID_RES: seg = rx.sub(" ", seg)
        parts.append(seg); parts.append(m.group(0)); pos = m.end()
    seg = s[pos:]
    for rx in _INTERNAL_ID_RES: seg = rx.sub(" ", seg)
    parts.append(seg)
    return "".join(parts)
def clean(t):
    s = str(t or "").replace("|", "/").replace("`", "'")
    s = _strip_internal_ids(s)
    s = re.sub(r"[（(]\s*[）)]", " ", s)
    s = re.sub(r"\s+([，。；：、])", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()
# Shared G4 rule (write side + publish side): real outcome dimension on B side, no call-count-only / multiple-only / empty-run disguises.
OUTCOME_METRIC_RE = re.compile(
    r"(?:\$\s*\d|\d+(?:\.\d+)?\s*(?:USD|美元|元|刀|tokens?)(?![A-Za-z0-9]))"
    r"|(?:\d+(?:\.\d+)?\s*(?:ms|毫秒|sec(?:onds?)?|s|秒|min(?:utes?)?|分钟|小时|h)(?![A-Za-z0-9]))"
    r"|(?:(?:端到端|全链路|整单|任务|交互|对话|有效解决)[^。；;，,\n]{0,16}?\d+(?:\.\d+)?\s*(?:轮|turns?)(?![A-Za-z0-9])|\d+(?:\.\d+)?\s*(?:轮|turns?)\s*(?:完成|交付|闭环|收敛|解决|通过|达标))"
    r"|(?:\d+(?:\.\d+)?\s*(?:KB|MB|GB|B|M|字节)(?![A-Za-z0-9]))"
    r"|(?:(?:耗时|墙钟|时长|延迟|latency|P50|P90|P99|E2E|TTFT|成本|费用|金额|单价|价格)\s*(?:降低|下降|减少|缩短|提升|提高|增加|上涨|降|升|省|压降|削减|降至|降到|提升至|达到|为|[:=])?\s*(?:[$¥]\s*)?\d+(?:\.\d+)?%?)"
    r"|(?:(?:降|降低|下降|减少|缩短|提升|提高|增加|省|省下|压降|削减|增|涨)\s*(?:至|到|了|为)?\s*\d+(?:\.\d+)?\s*%)"
    r"|(?:(?:漏网|漏检|误杀|误报|误触|报错|错误|失败|超时|fallback|逃逸|FN|FP|P0|P1|P2|回归|返工|僵尸|未关|超标|违规|裸#n|截断|脏行|重复置顶|越权|异常|错|污染|泄露|误折|伪升|偏差|缺口|缺陷|问题|盲区|冗余|真P1|真P0)\s*[:=<>≤≥]?\s*\d+)"
    r"|(?:\d+\s*(?:个|条|次|项|例|单|%)?\s*(?:漏网|漏检|误杀|误报|误触|报错|错误|失败|超时|fallback|逃逸|回归|返工|僵尸|未关|超标|违规|裸#n|截断|脏行|重复置顶|越权|异常|污染|泄露|误折|伪升|偏差|缺口|缺陷|问题|盲区|冗余|真P1|真P0))"
    r"|(?:(?:漏网率|漏检率|误杀率|误报率|误触率|报错率|错误率|失败率|超时率|逃逸率|回归率|异常率)\s*[:=]?\s*\d+(?:\.\d+)?%?)"
    r"|(?:零(?:缺陷|返工|漏检|误杀|误报|误触|超时|回归|异常|错|污染|泄露|截断|裸#n|越权|额外工具))"
    r"|(?:\d+\s*/\s*\d+\s*=\s*\d+%?)"
    r"|(?:\d+\s*/\s*\d+\s*(?:一次|全部|均|全)?\s*(?:通过|提交|成功|一致|命中|合格))"
    r"|(?:\d+(?:\.\d+)?%\D{0,8}(?:一致|匹配|成功|命中|通过|达标|全|纯读|覆盖|省|降|增|提升|提高|减少|缩短|下降|降低|节省|省下|回落|收窄|压降|增加))"
)
EMPTY_RUN_RE = re.compile(
    r"(?:无变更空跑|空跑路径|仅走空跑|空跑|暂无真实流量|无实盘样本|零实盘样本|无样本|未观测到样本|尚无实盘|暂无实盘|未命中真实路径|未触发正路径|(?<![0-9.])0\s*(?:个)?\s*(?:真实(?:单|样本|流量|变更)|样本|单样本)|(?:实测|实盘|有效样本|样本)\s*[:=：]?\s*0\s*单|(?<![0-9.])(?<!(?:返工|缺陷|漏检|拦截|失败|错误|报错|误报|异常|超时|逃逸|回归|问题|违规|超标))(?<!(?:返工|缺陷|漏检|拦截|失败|错误|报错|误报|异常|超时|逃逸|回归|问题|违规|超标) )0\s*(?:个)?\s*单(?!\s*(?:返工|缺陷|漏检|拦截|失败|错误|报错|误报|异常|超时|逃逸|回归|问题|违规|超标))|零样本|零实盘|零单)"
    r"|(?i:(?<![A-Za-z0-9_])(?:N|n|samples?|sample_size|samplesize|实盘单数|有效样本|样本数|样本量)\s*[:=：]\s*0(?![0-9.]))"
    r"|(?<![\w=])(?:\d+\s*/\s*0)(?![\d.])"
)
COUNT_ONLY_RE = re.compile(r"(?:(?:调用|拦截|工具调用|规则拦截|轮次|API\s*调用|tool\s*calls?)\s*(?:次数|轮数|数|量)?\s*[:=：]?\s*\d+(?:\.\d+)?\s*(?:次|轮|回合|turns?)|turns?\s*[:=：]\s*\d+(?:\.\d+)?)", re.I)
AB_VALIDATE_SEP_RES = (
    re.compile(r"\s*(?:→|->)\s*(?=B\s*[\(:：（])"),
    re.compile(r"\s+(?:→|->|vs\.?|对比)\s+", re.I),
    re.compile(r"(?:→|->|\bvs\.?\b)", re.I),
)
def split_ab_metrics(ab):
    s = clean(ab)
    for rx in AB_VALIDATE_SEP_RES:
        m = rx.search(s)
        if m: return s[:m.start()].strip(), s[m.end():].strip()
    if PAIRED_AB_RE.search(s):
        m = re.search(r"(?<![A-Za-z0-9_])B\s*[\(:：（]", s)
        if m and m.start() > 0: return s[:m.start()].strip(), s[m.start():].strip()
    return "", ""
def validate_ab_metrics(ab):
    s = clean(ab)
    if not s: return ["missing_paired_ab"]
    a_side, b_side = split_ab_metrics(s)
    if len(a_side) < 4 or not re.search(r"\d", a_side) or len(b_side) < 4:
        return ["missing_paired_ab"]
    errs = []
    if not OUTCOME_METRIC_RE.search(COUNT_ONLY_RE.sub("", b_side)): errs.append("b_side_missing_outcome_metric")
    if EMPTY_RUN_RE.search(b_side): errs.append("empty_run_zero_sample")
    if re.search(r"(?:(?:沿用|复用|照搬|套用|借用|引用|使用|用)\s*A\s*侧|(?:同|等于|等同)\s*A\s*侧|A\s*侧(?:指标|结果|耗时|数据)?(?:沿用|复用|照搬|套用|借用|引用|不变|相同))", b_side, re.I): errs.append("b_side_uses_a_side_metric")
    return errs
def validate_write(a, stage, ab, it=None):
    if stage in ("ab", "verified") and (a.cmd == "add" or a.stage is not None or a.ab_metrics is not None):
        s = clean(ab)
        errs = validate_ab_metrics(s)
        if errs: raise ValueError(f"cannot set stage={stage} ({','.join(errs)}): ab_metrics requires paired A->B contrast with real outcome metric and non-empty sample")
        if stage == "verified" and PENDING_RE.search(s): raise ValueError("cannot set stage=verified (pending_or_unmet): ab_metrics contains pending/unmet marker")
    if stage == "verified" and (a.cmd == "add" or a.stage == "verified" or a.reviewed_by is not None):
        rb = clean(a.reviewed_by if a.reviewed_by is not None else (it or {}).get("reviewed_by"))
        if rb.lower() not in ALLOWED_REVIEWERS: raise ValueError("verified requires --reviewed-by in {Planner, Planner, Owner}")
def cut(t, n):
    raw = t.encode("utf-8")
    if len(raw) <= n: return t
    if n < 3: return raw[:max(0, n)].decode("utf-8", "ignore")
    s = raw[:n - 1].decode("utf-8", "ignore")
    floor = max(1, int(len(s) * 0.6))
    best = 0
    for m in re.finditer(r"[。！？!?；;，,、：:\s]", s):
        if m.end() >= floor: best = m.end()
    if best: s = s[:best].rstrip()
    return s + "…"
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
    q = ",".join("?" * len(ids)); out = {}; found = False
    for db in (items_db, ledger_db):
        if not os.path.isfile(db): continue
        found = True
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)) as con:
                cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
                if db == items_db and cols:
                    upd_expr = "i.updated_at" if "updated_at" in cols else "i.last_activity_at"
                    note_expr = "i.close_note" if "close_note" in cols else "''"
                    wait_expr = "i.wait_event" if "wait_event" in cols else "NULL"
                    ev_cols = {r[1] for r in con.execute("PRAGMA table_info(item_events)")}
                    if "id" in ev_cols and "data" in ev_cols:
                        sql = f"SELECT i.number, i.status, {upd_expr}, i.closed_at, {note_expr}, e.data FROM items i LEFT JOIN item_events e ON e.id = {wait_expr} WHERE i.number IN ({q})"
                    else:
                        sql = f"SELECT i.number, i.status, {upd_expr}, i.closed_at, {note_expr}, NULL FROM items i WHERE i.number IN ({q})"
                else:
                    tcols = {r[1] for r in con.execute("PRAGMA table_info(item_meta)")}
                    if not tcols: continue
                    wait_expr = "wait_until" if "wait_until" in tcols else "''"
                    sql = f"SELECT item_id, status, updated_at, NULL, decided_note, {wait_expr} FROM item_meta WHERE item_id IN ({q})"
                rows = con.execute(sql, ids).fetchall()
        except Exception: continue
        for num, status, upd, cls, cnote, extra in rows:
            try: note = str(json.loads(extra).get("note", "")) if db == items_db and extra else ""
            except Exception: note = ""
            rec = {"status": str(status or ""), "updated_at": upd, "closed_at": cls, "close_note": str(cnote or ""), "wait_note": note, "wait_until": "" if db == items_db else str(extra or "")}
            prev = out.get(int(num))
            if prev is None:
                out[int(num)] = rec
            else:
                for k, v in rec.items():
                    if not prev.get(k) and v: prev[k] = v
    return out, found
def _progress_for(it):
    st = it.get("stage")
    val = clean(it.get(NOTES.get(st, "apply_note")))
    if val: return val
    for k in ("apply_note", "code_note", "plan_note"):
        val = clean(it.get(k))
        if val: return val
    return "-"
def _ab_for(it):
    val = clean(it.get("ab_metrics"))
    if val: return val
    return "待实测" if it.get("stage") in ("plan", "code", "apply") else "-"
def render(data, out, max_bytes=DEFAULT_MAX_BYTES, stale_ids=None, now=None):
    items = data.get("items") or []
    if any(it.get("stage") not in STAGES for it in items): raise ValueError(f"invalid stage: {[it.get('stage') for it in items if it.get('stage') not in STAGES]}")
    now = (now or dt.datetime.now(CST)).astimezone(CST); today = now.astimezone(CST).date()
    ts = lambda it: parse_ts(it.get("updated_at")); stamps = [t for t in map(ts, items) if t]; latest = max(stamps) if stamps else now
    active = [i for i in items if i["stage"] not in CLOSED]
    ver = sorted([i for i in items if i["stage"] in CLOSED], key=lambda i: close_ts(i) or dt.datetime(1970, 1, 1, tzinfo=CST), reverse=True)
    recent = [i for i in ver if (t := close_ts(i)) and t.astimezone(CST).date() == today]
    def build(act, vis, w):
        lines = [f"> 更新: {latest.strftime('%Y-%m-%d %H:%M')} (+08:00)"]
        if act or vis:
            lines += ["| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |", "|---|---|---|---|---|"]
            for it in act + vis:
                st = it["stage"]
                c = [clean(it.get("title")), STAGES[st], _progress_for(it), _ab_for(it), clean(it.get("next_check")) or "-"]
                if w: c = [cut(c[0], w[0]), c[1], cut(c[2], w[1]), cut_ab(c[3], w[2]), cut(c[4], w[3])]
                lines.append("| " + " | ".join(c) + " |")
        else:
            lines.append("- 暂无活跃及今日闭环改进项")
        ha, ht = len(active) - len(act), len(recent) - len(vis)
        if ha or ht: lines.append("> 另 " + " / ".join(([f"{ha} 项活跃"] if ha else []) + ([f"{ht} 项今日闭环"] if ht else [])) + "(略)")
        return "\n".join(lines) + "\n"
    def fit(a, v, w): raw = build(a, v, w); return raw if len(raw.encode("utf-8")) <= max_bytes else None
    cands = [(active, recent, None), (active, recent[:3], None)]
    cands += [(active, recent[:3], w) for w in WIDTHS[1:4]]
    cands += [(active, recent[:vk], w) for vk in (2, 1, 0) for w in WIDTHS[1:4]]
    cands += [(active, recent[:vk], w) for w in WIDTHS[4:] for vk in (3, 2, 1, 0)]
    raw = next((r for a, v, w in cands if (r := fit(a, v, w))), None)
    if not raw:
        raw = next((r for k in range(1, len(active) + 1) if (r := fit(active[:len(active) - k], [], WIDTHS[-1]))), None)
    if not raw: raw = build([], [], WIDTHS[-1])
    if len(raw.encode("utf-8")) > max_bytes: raw = raw.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    raw_b = raw.encode("utf-8"); same = os.path.isfile(out) and pathlib.Path(out).read_bytes() == raw_b
    if not same: write_atomic(out, raw)
    return {"ok": True, "out": out, "bytes": len(raw_b), "total": len(items), "active": len(active), "verified": len(ver), "verified_today": len(recent)}
def cmd_list(a):
    for it in [i for i in load_json(a.json)["items"] if not a.stage or i.get("stage") == a.stage]:
        if it.get("stage") not in STAGES: raise ValueError(f"invalid stage: {it.get('stage')!r}")
        print(" | ".join("" if it.get(k) is None else str(it.get(k)) for k in ("id", "stage", "item_id", "title", "ab_metrics", "next_check")))
_STATUS_STAGE_COMPAT = {
    "planned": {"plan"},
    "working": {"plan", "code", "apply", "ab"},
    "waiting": {"plan", "code", "apply", "ab"},
    "done": {"verified", "canceled"},
    "canceled": {"canceled"},
}
def _is_standalone(it):
    return it.get("standalone") is True or str(it.get("tracking") or "").strip() == "doc_only"
def _wait_window_drift(it, row, entry, upd):
    if not row or row.get("status") != "waiting": return False
    db_win = extract_window(row.get("wait_note") or "", ref=upd, roll_midnight=True) or extract_window(row.get("wait_until") or "", ref=upd, roll_midnight=True)
    if not db_win: return False
    ledger_win = extract_window(it.get("next_check"), ref=entry, roll_midnight=False)
    return ledger_win != db_win
def _substantive_newer(it, row, entry, upd):
    if not (upd and row and row.get("status") not in ("done", "canceled")): return False
    if entry is not None and upd <= entry: return False
    if _wait_window_drift(it, row, entry, upd): return True
    st = row.get("status") or ""
    compat = _STATUS_STAGE_COMPAT.get(st)
    if compat is not None and (it.get("stage") or "") not in compat:
        return True
    return False
def cmd_sync(a):
    os.makedirs(os.path.dirname(os.path.abspath(a.json)) or ".", exist_ok=True)
    with open(a.json + ".lock", "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = load_json(a.json); items = data["items"]; now = dt.datetime.now(CST); changed, closed, active, stale = False, [], [], []
        states, db_ok = load_item_states([iid(it) for it in items if it.get("stage") not in CLOSED], a.items_db, a.ledger_db)
        for it in items if db_ok else []:
            if _is_standalone(it): continue
            row = states.get(iid(it))
            if it.get("stage") in CLOSED or not row: continue
            st = row["status"]; entry = parse_ts(it.get("updated_at")); upd = ms_ts(row.get("updated_at")); cts = ms_ts(row.get("closed_at")) or upd
            if st == "done" and cts and (entry is None or cts > entry) and it.get("stage") in ("apply", "ab"): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "done_needs_review"})
            elif st == "canceled" and cts and (entry is None or cts > entry) and it.get("stage") != "plan": it["stage"] = "canceled"; it["next_check"] = "已取消"; it["closed_at"] = cts.isoformat(timespec="seconds"); it["updated_at"] = cts.isoformat(timespec="seconds"); closed.append(it.get("id")); changed = True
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
            entry = parse_ts(it.get("updated_at"))
            wt = win_ts(extract_window(it.get("next_check"), ref=entry, roll_midnight=False), now)
            if _is_standalone(it):
                if wt and (now - wt) > dt.timedelta(minutes=30): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "next_check_overdue"})
                continue
            row = states.get(iid(it)); upd = ms_ts(row.get("updated_at")) if row else None; st = row["status"] if row else ""; cts = (ms_ts(row.get("closed_at")) or upd) if row else None
            mismatch = row and cts and (entry is None or cts > entry) and ((st == "done" and it["stage"] in ("plan", "code")) or (st == "canceled" and it["stage"] == "plan"))
            if mismatch: stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "item_closed_mismatch"})
            elif db_ok and (iid(it) is None or row is None or st in ("done", "canceled")): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "orphaned_active_without_item"})
            elif wt and (now - wt) > dt.timedelta(minutes=30): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "next_check_overdue"})
            elif _substantive_newer(it, row, entry, upd): stale.append({"id": it.get("id"), "item_id": it.get("item_id"), "reason": "item_newer"})
        if changed: data["updated_at"] = now.isoformat(timespec="seconds"); write_atomic(a.json, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        res = render(data, a.out, a.max_bytes, stale_ids=[s["id"] for s in stale])
        for it in items:
            if not _is_standalone(it):
                _wl_sync_improvement(it, json_path=a.json)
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
                rec = {"id": nid, "title": a.title, "item_id": a.item_id, "stage": a.stage, "plan_note": a.plan_note or "", "code_note": a.code_note or "", "apply_note": a.apply_note or "", "ab_metrics": a.ab_metrics or "", "next_check": a.next_check or "", "updated_at": now_iso, "reviewed_by": clean(a.reviewed_by or "")}
                if a.stage in CLOSED: rec["closed_at"] = now_iso
                items.append(rec)
            else:
                it = next((i for i in items if int(i.get("id", -1)) == a.id), None)
                if it is None: raise ValueError(f"id not found: {a.id}")
                prev_stage, prev_upd = it.get("stage"), it.get("updated_at")
                validate_write(a, a.stage if a.stage is not None else it.get("stage"), a.ab_metrics if a.ab_metrics is not None else it.get("ab_metrics"), it)
                for f in FIELDS:
                    if getattr(a, f, None) is not None: it[f] = getattr(a, f)
                if a.reviewed_by is not None: it["reviewed_by"] = clean(a.reviewed_by)
                if it.get("stage") in CLOSED:
                    if prev_stage in CLOSED:
                        if not it.get("closed_at"):
                            pt = parse_ts(prev_upd)
                            if pt: it["closed_at"] = pt.isoformat(timespec="seconds")
                            elif prev_upd: it["closed_at"] = prev_upd
                    else:
                        it["closed_at"] = now_iso
                elif prev_stage in CLOSED:
                    it.pop("closed_at", None)
                it["updated_at"] = now_iso
            data["updated_at"] = now_iso
            write_atomic(a.json, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            _wl_sync_improvement(rec if a.cmd == "add" else it, json_path=a.json)
            print(json.dumps(render(data, a.out, a.max_bytes), ensure_ascii=False)); return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: {exc}\n"); return 1

if __name__ == "__main__":
    sys.exit(main())
