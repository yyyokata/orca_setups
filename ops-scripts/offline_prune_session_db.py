#!/usr/bin/env python3
"""Offline prune of ended Orca sessions from agent-session-domain.db (dry-run read-only by default)."""
import argparse, hashlib, json, os, shlex, shutil, sqlite3, subprocess, sys, time, urllib.parse
from pathlib import Path
VC_TABLES = [
    ("journal_items", "item_id", "payload_json,original_stop_note_json,wire_json,wire_blob,detail_json,outline_source_json,output_blob,item_owner_json"),
    ("journal_outline_cache", "", "outline_json"), ("journal_item_subagent_names", "subagent_id,item_id", ""),
    ("journal_item_tombstones", "item_id", ""), ("journal_removed_turns", "turn_id", ""), ("journal_item_aliases", "provider_item_id", "echo_json"),
    ("journal_submission_attempts", "message_id,attempt_sequence,attempt_index", "payload_json"), ("journal_send_receipts", "message_id", "payload_json"),
    ("journal_settlements", "settlement_id", ""), ("journal_input_end_observations", "source_item_key", "observation_json"),
    ("journal_queue_cards", "message_id", "payload_json,item_owner_json"), ("journal_queue_clear_members", "message_id", ""),
    ("journal_edit_leases", "owner_id,caller_key,edit_id", ""), ("journal_provider_activity", "fence", ""), ("journal_events", "sequence", "changes_json")]
VC_NAMES = [t[0] for t in VC_TABLES]
CLEANUP_TABLES = "journal_chat_state journal_rewind_checkpoints journal_connector_replies agent_session_tabs agent_session_background agent_session_attachment_claims".split(); VALIDATE_TABLES = VC_NAMES + "journal_chat_state agent_session_records agent_session_command_receipts journal_rewind_checkpoints journal_text_tail journal_delivered_prompts journal_ended_turn_rows journal_ended_turn_counts journal_prompt_backfill".split()
REQUIRED_TABLES = VC_NAMES + ["journal_chat_state", "agent_session_records"]
TERMINAL = {"completed", "failed", "canceled", "cancelled"}
JS = r"""
const {DatabaseSync}=require("node:sqlite"),fs=require("fs"),cfg=JSON.parse(fs.readFileSync(0,"utf8")),out={};
const ro=p=>{if(!fs.existsSync(p))throw Error("missing_file:"+p);const d=new DatabaseSync(p,{readOnly:true});d.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=2000");return d;};
const tabs=d=>d.prepare("select name from sqlite_master where type='table'").all().map(r=>r.name);
const del=(db,t,sids)=>{const p=db.prepare(`DELETE FROM "${t}" WHERE session_id=?`);let n=0;for(const s of sids)n+=Number(p.run(s).changes);return n;};
if(cfg.mode==="snapshot"){try{const s=ro(cfg.domain),o=ro(cfg.orch),b=ro(cfg.items);out.domainTables=tabs(s);
 out.sessions=s.prepare("select r.session_id sid,r.record_json j,c.last_activity_at la from agent_session_records r left join journal_chat_state c on c.session_id=r.session_id").all().map(r=>{const j=JSON.parse(r.j),lt=j.lastTurn||{},loc=j.location||{},cc=j.conversationCommand,repl=cc&&cc.command==="clear"&&cc.phase==="committed"&&typeof cc.replacementSessionId==="string"&&cc.replacementSessionId?cc.replacementSessionId:null;return {sid:r.sid,createdAt:j.createdAt??null,lastTurnAt:lt.at??null,lastTurnState:lt.state??null,lease:j.lease?j.lease.claimStatus??null:null,wsKind:loc.workspaceKind??null,wsId:loc.workspaceId??null,launchDir:j.launchDirectory??null,hasBotCtx:Boolean(j.botContextKeys),conv:j.conversationName??"",chatStateAt:r.la??null,repl:repl};});out.totalRecords=out.sessions.length;
 out.tabs=[...new Set(s.prepare("select session_id from agent_session_tabs").all().map(r=>r.session_id))];out.bg=[...new Set(s.prepare("select session_id from agent_session_background").all().map(r=>r.session_id))];out.vcTotals={};out.vcBySession={};out.journalItemRows={};
 for(const [t,keys,payloads] of cfg.vc){if(!out.domainTables.includes(t))continue;const cols=[...new Set(["session_id","epoch",...keys.split(","),...payloads.split(",")].filter(Boolean))];const expr=cols.map(c=>`COALESCE(length(CAST("${c}" AS BLOB)),0)`).join("+");
  let tot=0;const m={};for(const r of s.prepare(`select session_id sid,sum(${expr}) wb from "${t}" group by session_id`).all()){const v=Number(r.wb||0);m[r.sid]=v;tot+=v;}out.vcTotals[t]=tot;out.vcBySession[t]=m;
  if(t==="journal_items")for(const r of s.prepare("select session_id sid,count(*) c from journal_items group by session_id").all())out.journalItemRows[r.sid]=Number(r.c);}
 out.dispatch=o.prepare("select id,assignee_orca_session_id a,creator_orca_session_id c,status from dispatch_contexts").all();out.resources=o.prepare("select owner_dispatch_id d,ownership_state o,release_state r from worker_terminal_resources").all();const open="status not in ('done','canceled')";
 out.itemChatIds=[...new Set(b.prepare(`select chat_id c from items where ${open} and chat_id is not null and chat_id!=''`).all().map(r=>r.c))];out.itemLinks=b.prepare(`select l.kind k,l.ref ref from item_links l join items i on i.uid=l.item_uid where i.${open}`).all();
 const hs=new Set(),ac=new Set(),scan=t=>{if(!t)return;const re=/chat-scratch\/([0-9a-f]{32})/g;let m;while((m=re.exec(String(t))))hs.add(m[1]);};
 for(const r of b.prepare(`select title,description from items where ${open}`).all()){scan(r.title);scan(r.description);}for(const r of b.prepare(`select e.data d,e.actor a from item_events e join items i on i.uid=e.item_uid where i.${open}`).all()){scan(r.d);try{const a=JSON.parse(r.a||"{}");if(a&&a.chatId)ac.add(String(a.chatId));}catch{}}
 out.textHashes=[...hs];out.actorChatIds=[...ac];s.close();o.close();b.close();out.ok=true;
}catch(e){out.ok=false;out.error=String(e&&e.message||e);}}
else if(cfg.mode==="execute"){try{const db=new DatabaseSync(cfg.domain);db.exec("PRAGMA busy_timeout=2000; PRAGMA foreign_keys=ON;");
 const have=tabs(db);for(const t of cfg.requiredTables)if(!have.includes(t))throw Error("missing_table:"+t);const st={deletedRows:{},residual:{}};db.exec("BEGIN IMMEDIATE");
 try{for(const t of cfg.vcTables)st.deletedRows[t]=del(db,t,cfg.sids);
  for(const t of cfg.cleanupTables)st.deletedRows[t]=del(db,t,cfg.sids);st.deletedRows.agent_session_records=del(db,"agent_session_records",cfg.sids);
  for(const t of cfg.validateTables){const p=db.prepare(`SELECT count(*) c FROM "${t}" WHERE session_id=?`);let n=0;for(const x of cfg.sids)n+=Number(p.get(x).c);if(n)st.residual[t]=n;}
  if(Object.keys(st.residual).length){db.exec("ROLLBACK");out.ok=false;out.error="residual_rows";out.stats=st;}
  else{db.exec("COMMIT");const one=q=>db.prepare(q).all().map(r=>Object.values(r)[0]);st.integrityCheckBefore=one("PRAGMA integrity_check").join(",");st.foreignKeyCheck=db.prepare("PRAGMA foreign_key_check").all().length;st.pageSize=Number(one("PRAGMA page_size")[0]);st.pageCountBefore=Number(one("PRAGMA page_count")[0]);db.exec("VACUUM");st.integrityCheckAfter=one("PRAGMA integrity_check").join(",");st.pageCountAfter=Number(one("PRAGMA page_count")[0]);out.stats=st;out.ok=true;}
 }catch(e){try{db.exec("ROLLBACK");}catch{}throw e;}db.close();}catch(e){out.ok=false;out.error=String(e&&e.message||e);}}
process.stdout.write(JSON.stringify(out));
"""
class Fail(Exception):
    def __init__(self, code, message="", exit_code=1):
        super().__init__(code); self.code, self.message, self.exit_code = code, message or code, exit_code
def run_node(cfg):
    r = subprocess.run([shutil.which("node") or "node", "--no-warnings", "-e", JS], input=json.dumps(cfg), capture_output=True, text=True)
    if r.returncode != 0: raise Fail("node_sqlite_failed", (r.stderr or r.stdout)[-400:])
    out = json.loads(r.stdout)
    if not out.get("ok"): raise Fail(out.get("error") or "node_sqlite_error", json.dumps(out.get("stats") or {}))
    return out
def validate_chats(chats, path):
    if not isinstance(chats, list) or not all(isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] for c in chats): raise Fail("bot_chats_malformed", str(path))
    if not chats: raise Fail("bot_chats_empty", str(path))
    if not any(c.get("home") is True for c in chats): raise Fail("bot_chats_no_home", str(path))
    return chats
def load_chats_file(path):
    try: obj = json.loads(Path(path).read_text())
    except Exception as e: raise Fail("bot_chats_unreadable", f"{path}: {e}")
    if isinstance(obj, dict):
        if "ok" in obj and obj["ok"] is not True: raise Fail("bot_chats_ok_false" if obj["ok"] is False else "bot_chats_malformed", str(path))
        if isinstance(obj.get("result"), dict) and isinstance(obj["result"].get("chats"), list): obj = obj["result"]["chats"]
        elif isinstance(obj.get("chats"), list): obj = obj["chats"]
        elif obj and all(isinstance(v, list) for v in obj.values()): obj = [c for v in obj.values() for c in v]
        else: raise Fail("bot_chats_malformed", str(path))
    elif not isinstance(obj, list): raise Fail("bot_chats_malformed", str(path))
    return validate_chats(obj, path)
def collect_chats(args, state_dir, is_default):
    if args.bot_chats_json: return load_chats_file(args.bot_chats_json)
    if not is_default: return load_chats_file(state_dir / "bot-chats.json")
    if args.execute: raise Fail("bot_chats_snapshot_required", "orcad is stopped; export snapshot before stopping per runbook (`orca bot chats --all --json > ~/.orca/state/bot-chats-snapshot.json`) and pass --bot-chats-json", 2)
    names = []
    for p in sorted((state_dir / "bots").glob("*/bot.json")):
        try: n = json.loads(p.read_text()).get("name")
        except Exception as e: raise Fail("bot_registry_unreadable", f"{p}: {e}")
        if isinstance(n, str) and n: names.append(n)
    if not names: raise Fail("bot_registry_empty", str(state_dir / "bots"))
    orca, chats = shutil.which("orca") or str(state_dir / "cli" / "bin" / "orca"), []
    for name in names:
        try: r = subprocess.run([orca, "bot", "chats", "--bot", name, "--all", "--json"], capture_output=True, text=True, timeout=30); d = json.loads(r.stdout) if r.stdout.strip() else {}
        except Exception as e: raise Fail("bot_chats_cli_failed", f"{name}: {e}")
        if r.returncode != 0 or not d.get("ok") or not isinstance((d.get("result") or {}).get("chats"), list): raise Fail("bot_chats_cli_failed", f"{name}: {d.get('error') or r.stderr[-200:]}")
        chats.extend(d["result"]["chats"])
    return chats
def _ancestors():
    return {os.getpid(), os.getppid()}
ORCAD_BINS = {"orcad", "orcad.js", "orcad-server.js", "daemon-entry.js", "journal-sql-worker-entry.js", "journal-sql-reader-entry.js"}
def _is_orcad_cmd(toks): return any(os.path.basename(t) in ORCAD_BINS or "orcad-server.js" in t or "journal-sql-worker-entry.js" in t for t in toks)
def check_orcad_running(state_dir, db_path, is_default):
    skip, sd, target, found, holders = _ancestors(), {str(state_dir), str(state_dir.resolve())}, os.stat(db_path), [], []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) in skip: continue
        pid = int(entry.name)
        try: toks = [t for t in (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0") if t]
        except Exception: toks = []
        joined = " ".join(toks)
        if _is_orcad_cmd(toks):
            relevant = is_default or any(s in joined for s in sd)
            try: relevant = relevant or (bool(toks) and any(s in (entry / "environ").read_bytes().decode("utf-8", "replace") for s in sd))
            except Exception: pass
            if relevant: found.append({"pid": pid, "cmd": joined[:160]})
        try: fds = list((entry / "fd").iterdir())
        except Exception: fds = []
        for fd in fds:
            try:
                st = os.stat(fd)
                if st.st_dev == target.st_dev and st.st_ino == target.st_ino: holders.append({"pid": pid, "fd": fd.name}); break
            except Exception: continue
    if found or holders: raise Fail("orcad_running", json.dumps({"processes": found[:8], "dbHolders": holders[:8]}), 2)
def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""): h.update(chunk)
    return h.hexdigest()
def load_dbstat(db_path):
    try:
        con = sqlite3.connect("file:" + urllib.parse.quote(str(db_path), safe="/") + "?mode=ro", uri=True)
        try:
            con.execute("PRAGMA query_only=ON"); con.execute("PRAGMA busy_timeout=2000")
            rows = con.execute("SELECT m.tbl_name, SUM(d.pgsize) FROM dbstat d JOIN sqlite_master m ON m.name=d.name WHERE m.type IN ('table','index') GROUP BY m.tbl_name").fetchall()
            return {str(k): int(v or 0) for k, v in rows}
        finally: con.close()
    except Exception: return {}
def workspace_exists(ws_id):
    if not ws_id or "::" not in str(ws_id): return True
    path = str(ws_id).split("::", 1)[1].split("::workspace:")[0]
    return bool(path) and os.path.exists(path)
def activity_ms(sess, chat):
    vals = [float(v) for v in (sess.get("chatStateAt"), sess.get("lastTurnAt"), chat.get("lastActivityAt") if chat else None) if isinstance(v, (int, float)) and v > 0]
    if vals: return max(vals)
    c = sess.get("createdAt")
    return float(c) if isinstance(c, (int, float)) and c > 0 else None
def estimate(sids, snap, dbstat):
    total = jbytes = 0.0
    for t in VC_NAMES:
        tw = float(snap["vcTotals"].get(t) or 0)
        if tw <= 0: continue
        cw = sum(float((snap["vcBySession"].get(t) or {}).get(s, 0)) for s in sids)
        if cw <= 0: continue
        alloc = (cw / tw) * dbstat[t] if dbstat.get(t) else cw
        total += alloc
        if t == "journal_items": jbytes = alloc
    if snap.get("totalRecords"):
        for t in ("agent_session_records", "journal_chat_state"):
            if dbstat.get(t): total += (len(sids) / snap["totalRecords"]) * dbstat[t]
    return int(round(total)), int(round(jbytes))
def analyze(snap, chats, days, now_ms, dbstat, bot_dirs):
    cutoff, chat_map = days * 86400000.0, {str(c["id"]): c for c in chats}
    home_ids = {sid for sid, c in chat_map.items() if c.get("home") is True}
    closed_ids = {sid for sid, c in chat_map.items() if c.get("home") is not True and c.get("closed") is True}
    open_chat_ids = {sid for sid, c in chat_map.items() if c.get("home") is not True and c.get("closed") is not True}
    ctxmap = {r["id"]: r for r in snap["dispatch"]}; by_assignee = {}
    for r in snap["dispatch"]:
        if r.get("a"): by_assignee.setdefault(r["a"], []).append(r)
    active_worker = {sid for sid, rows in by_assignee.items() if any((r.get("status") or "") not in TERMINAL for r in rows)}
    for r in snap["resources"]:
        c = ctxmap.get(r.get("d")) if r.get("o") != "released" or r.get("r") != "released" else None
        if c and c.get("a"): active_worker.add(c["a"])
    sids = [s["sid"] for s in snap["sessions"]]; record_ids = set(sids)
    lineage = {s["sid"]: s.get("repl") for s in snap["sessions"]}
    lineage_protected = {sid for sid, r in lineage.items() if isinstance(r, str) and r and r in record_ids}
    hash_to_sid = {hashlib.sha256(s.encode()).hexdigest()[:32]: s for s in sids}
    strict_items = set(snap["itemChatIds"])
    for l in snap["itemLinks"]:
        k, ref = l.get("k"), l.get("ref")
        if not ref: continue
        if k == "dispatch": strict_items.update(x for c in [ctxmap.get(ref)] if c for x in (c.get("a"), c.get("c")) if x)
        elif k in ("assignee", "creator", "automation"): strict_items.add(ref)
    strict_items.update(hash_to_sid[h] for h in snap["textHashes"] if h in hash_to_sid)
    item_protected = strict_items | set(snap["actorChatIds"])
    tabs, bg, metas, missing = set(snap["tabs"]), set(snap["bg"]), {}, []
    for s in snap["sessions"]:
        sid, chat = s["sid"], chat_map.get(s["sid"])
        if chat is not None: cat = "bot_home" if chat.get("home") is True else ("bot_sub_closed" if chat.get("closed") is True else "bot_sub_open")
        else:
            ld = str(s.get("launchDir") or ""); cat = "bot_chat_unlisted" if s.get("hasBotCtx") or any(bd and ld.startswith(bd) for bd in bot_dirs) else (("worker_review" if "[review" in str(s.get("conv") or "").lower() else "worker_dispatch") if sid in by_assignee else "other_no_dispatch")
        orphan = s.get("wsKind") == "git-worktree" and not workspace_exists(s.get("wsId"))
        act = activity_ms(s, chat)
        if act is None: missing.append(sid); continue
        metas[sid] = {"sid": sid, "cat": cat, "orphan": orphan, "at": act, "home": sid in home_ids or cat == "bot_home",
                      "open": sid in open_chat_ids or s.get("lastTurnState") == "open" or s.get("lease") == "live" or sid in tabs or sid in bg,
                      "item": sid in item_protected, "worker": sid in active_worker}
    candidates = []
    for sid, m in metas.items():
        cat = m["cat"]; allowed = cat in ("worker_dispatch", "worker_review", "bot_sub_closed")
        if cat in ("worker_dispatch", "worker_review"): allowed = allowed and bool(by_assignee.get(sid)) and all((r.get("status") or "") in TERMINAL for r in by_assignee[sid])
        if cat == "bot_sub_closed": allowed = allowed and sid in closed_ids
        if (now_ms - m["at"]) > cutoff and allowed and not (m["home"] or m["open"] or m["item"] or m["worker"]) and sid not in lineage_protected: candidates.append(sid)
    cand_set = set(candidates); open_protected = open_chat_ids | {sid for sid, m in metas.items() if m["open"]}
    hard = {"home_chat_hits": len(cand_set & home_ids), "open_subchat_hits": len(cand_set & open_protected), "active_item_hits": len(cand_set & item_protected),
            "manual_other_hits": len(cand_set & {sid for sid, m in metas.items() if m["cat"] == "other_no_dispatch"})}
    by_category = {}
    for cat in ("worker_dispatch", "worker_review", "bot_sub_closed", "deleted_worktree_orphan"):
        sub = {sid for sid in cand_set if metas[sid]["orphan"]} if cat == "deleted_worktree_orphan" else {sid for sid in cand_set if metas[sid]["cat"] == cat}
        est, jest = estimate(sub, snap, dbstat)
        by_category[cat] = {"sessions": len(sub), "journalItemsRows": sum(int(snap["journalItemRows"].get(sid, 0)) for sid in sub), "estimatedReclaimBytes": est, "estJournalItemsBytes": jest}
    total_est, total_jest = estimate(cand_set, snap, dbstat)
    orphan_other = [m for m in metas.values() if m["cat"] == "other_no_dispatch" and m["orphan"]]
    orphan_all = {m["sid"] for m in orphan_other}; orphan_old = {m["sid"] for m in orphan_other if (now_ms - m["at"]) > cutoff}
    oa_est, oa_j = estimate(orphan_all, snap, dbstat); oo_est, oo_j = estimate(orphan_old, snap, dbstat)
    return {"candidates": [{"sessionId": sid, "category": metas[sid]["cat"], "deletedWorktreeOrphan": metas[sid]["orphan"], "lastActivityAt": int(metas[sid]["at"]),
                            "ageDays": round((now_ms - metas[sid]["at"]) / 86400000.0, 2), "journalItemsRows": int(snap["journalItemRows"].get(sid, 0))}
                           for sid in sorted(cand_set, key=lambda x: (metas[x]["cat"], -metas[x]["at"], x))],
            "summary": {"byCategory": by_category, "totalSessions": len(cand_set)}, "estimatedReclaimBytes": total_est, "estJournalItemsBytes": total_jest,
            "hardChecks": hard, "excludedOtherNoDispatchOrphans": {"allSessions": len(orphan_all), "allEstimatedReclaimBytes": oa_est, "allEstJournalItemsBytes": oa_j,
            "olderThanDaysSessions": len(orphan_old), "olderThanDaysEstimatedReclaimBytes": oo_est, "olderThanDaysEstJournalItemsBytes": oo_j}, "skippedMissingActivity": len(missing),
            "protectedLineageRoots": [{"sessionId": sid, "replacementSessionId": lineage[sid], "reason": "protected:lineage_root"} for sid in sorted(lineage_protected)]}
def emit(result, as_json):
    if as_json: print(json.dumps(result, ensure_ascii=False, indent=2)); return
    if not result.get("ok") or result.get("errors"): print("ERROR:", json.dumps(result.get("errors"), ensure_ascii=False)); return
    s = result.get("summary") or {}
    print(f"ok={result['ok']} mode={result['mode']} days={result['days']} candidates={s.get('totalSessions', 0)} estReclaimBytes={result.get('estimatedReclaimBytes', 0)} estJournalItemsBytes={result.get('estJournalItemsBytes', 0)}")
    print("hardChecks:", json.dumps(result.get("hardChecks"), ensure_ascii=False))
    for c in result.get("candidates", []): print(f"  {c['category']} {c['sessionId']} ageDays={c['ageDays']} orphan={c['deletedWorktreeOrphan']}")
def main(argv=None):
    now_ms = time.time() * 1000.0
    p = argparse.ArgumentParser(description="Offline prune ended sessions from Orca agent-session-domain.db")
    p.add_argument("--days", type=float, default=7.0); p.add_argument("--state-dir", default=None)
    p.add_argument("--json", action="store_true"); p.add_argument("--execute", action="store_true"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--confirm-orcad-stopped", action="store_true"); p.add_argument("--backup-dir", default=None)
    p.add_argument("--bot-chats-json", default=None); args = p.parse_args(argv)
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else (Path.home() / ".orca")
    try: is_default = state_dir.resolve() == (Path.home() / ".orca").resolve()
    except OSError: is_default = False
    result = {"ok": False, "mode": "execute" if args.execute else "dry-run", "days": args.days, "stateDir": str(state_dir), "errors": []}
    try:
        if not (args.days > 0) or args.days == float("inf"): raise Fail("invalid_days", "--days must be a positive finite number")
        if args.execute and args.dry_run: raise Fail("conflicting_mode_flags", "--dry-run and --execute are mutually exclusive", 2)
        if args.execute:
            miss = [n for n, ok in (("--confirm-orcad-stopped", args.confirm_orcad_stopped), ("--backup-dir", bool(args.backup_dir))) if not ok]
            if miss: raise Fail("execute_requires_flags", "missing " + ",".join(miss), 2)
        elif args.confirm_orcad_stopped or args.backup_dir: raise Fail("execute_flag_required", "--confirm-orcad-stopped/--backup-dir require --execute", 2)
        domain, orch, items = state_dir / "agent-session-domain.db", state_dir / "orchestration.db", state_dir / "bot-items.sqlite"
        for path in (domain, orch, items):
            if not path.is_file(): raise Fail("missing_database", str(path))
        if args.execute: check_orcad_running(state_dir, domain, is_default)
        chats = collect_chats(args, state_dir, is_default)
        cfg = {"mode": "snapshot", "domain": str(domain), "orch": str(orch), "items": str(items), "vc": [list(t) for t in VC_TABLES]}
        dbstat = load_dbstat(domain); bot_dirs = [str(Path.home() / ".orca" / "bots") + os.sep, str(state_dir / "bots") + os.sep]
        report = analyze(run_node(cfg), chats, args.days, now_ms, dbstat, bot_dirs); result.update(report)
        if any(v != 0 for v in report["hardChecks"].values()): raise Fail("hard_check_failed", json.dumps(report["hardChecks"]))
        if not args.execute: result["ok"] = True; emit(result, args.json); return 0
        backup_dir = Path(args.backup_dir).expanduser()
        if backup_dir.exists(): raise Fail("backup_dir_exists", str(backup_dir), 2)
        db_size = domain.stat().st_size; need = max(int(db_size * 1.5), 3 * 1024 ** 3); probe = backup_dir.parent
        while not probe.exists() and probe.parent != probe: probe = probe.parent
        for label, d in (("backup", probe), ("db", state_dir)):
            free = shutil.disk_usage(d).free
            if free < need: raise Fail("insufficient_space", json.dumps({"filesystem": label, "free": free, "required": need}), 2)
        backup_dir.mkdir(parents=True, exist_ok=False); backup_files = {}
        for name in (domain.name, domain.name + "-wal", domain.name + "-shm"):
            src = state_dir / name
            if not src.exists(): continue
            dst = backup_dir / name; shutil.copy2(src, dst); src_sha, dst_sha = sha256_file(src), sha256_file(dst)
            if src_sha != dst_sha: raise Fail("backup_sha256_mismatch", name)
            backup_files[name] = src_sha
        result["execute"] = {"backupDir": str(backup_dir), "backupFilesSha256": backup_files, "bytesBefore": db_size}
        snap2 = run_node(cfg); missing_tables = [t for t in REQUIRED_TABLES if t not in set(snap2.get("domainTables") or [])]
        if missing_tables: raise Fail("schema_check_failed", json.dumps(missing_tables))
        report2 = analyze(snap2, chats, args.days, time.time() * 1000.0, load_dbstat(domain), bot_dirs)
        if any(v != 0 for v in report2["hardChecks"].values()): raise Fail("hard_check_failed", json.dumps(report2["hardChecks"]))
        result.update(report2); sids = [c["sessionId"] for c in report2["candidates"]]
        if not sids:
            result["execute"]["note"] = "no candidates on recheck; skipped delete and VACUUM"; result["ok"] = True; emit(result, args.json); return 0
        ex = run_node({"mode": "execute", "domain": str(domain), "sids": sids, "requiredTables": REQUIRED_TABLES, "vcTables": VC_NAMES, "cleanupTables": CLEANUP_TABLES, "validateTables": VALIDATE_TABLES})
        stats = ex["stats"]
        result["execute"].update({"deletedSessions": len(sids), "deletedRows": stats["deletedRows"], "residualRows": stats["residual"],
            "integrityCheck": stats["integrityCheckBefore"], "integrityCheckAfterVacuum": stats["integrityCheckAfter"], "foreignKeyCheck": stats["foreignKeyCheck"],
            "pageSize": stats["pageSize"], "pageCountBefore": stats["pageCountBefore"], "pageCountAfter": stats["pageCountAfter"], "bytesAfter": domain.stat().st_size,
            "rollbackCommand": "stop orcad; rm -f " + shlex.quote(str(state_dir / (domain.name + "-wal"))) + " " + shlex.quote(str(state_dir / (domain.name + "-shm"))) + "; cp -a " + shlex.quote(str(backup_dir)) + "/. " + shlex.quote(str(state_dir)) + "/; start orcad"})
        if stats["integrityCheckBefore"] != "ok" or stats["integrityCheckAfter"] != "ok" or stats["foreignKeyCheck"] != 0: raise Fail("integrity_check_failed", json.dumps(result["execute"]))
        result["ok"] = True; emit(result, args.json); return 0
    except Fail as e: result["ok"] = False; result["errors"].append({"code": e.code, "message": e.message}); emit(result, args.json); return e.exit_code
    except Exception as e: result["ok"] = False; result["errors"].append({"code": "internal_error", "message": str(e)}); emit(result, args.json); return 1
if __name__ == "__main__": sys.exit(main())
