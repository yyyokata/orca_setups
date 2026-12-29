#!/usr/bin/env python3
"""Zero-token local idle Orca worker reaper (dry-run by default; --live releases settled idle workers).
Any collection error aborts before any release; Python stdlib plus one read-only node:sqlite snapshot."""
from __future__ import annotations
import argparse, datetime as dt, fcntl, json, os, re, subprocess, sys, time
TERMINAL_STATES = {"succeeded", "failed", "stopped", "abandoned"}
WORKING_STATES = {"working", "running", "busy", "active"}
PARENT_SESSION_RE = re.compile(r"structured-agent-session-([0-9a-f-]{36})", re.IGNORECASE)
STRIP_ENV = ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE", "ORCA_CHAT_ID", "ORCA_STRUCTURED_SESSION")
MAX_LIST_PAGES = 20
class CollectionError(RuntimeError): pass
def _load_profile():
    path = os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json")
    try:
        with open(path, "r", encoding="utf-8") as fh: data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception: return {}
_PROFILE = _load_profile()
HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.path.abspath(os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca")))
STATE_DIR = os.path.join(ORCA_ROOT, "state")
DEFAULT_JSONL, DEFAULT_LOCK = os.path.join(STATE_DIR, "reap_idle_workers.jsonl"), os.path.join(STATE_DIR, "cron_reap_idle_workers.lock")
def build_env():
    env = dict(os.environ); env.setdefault("HOME", HOME); env.setdefault("TZ", "Asia/Shanghai")
    extra = [os.path.join(HOME, ".local", "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    env["PATH"] = ":".join(dict.fromkeys(extra + [p for p in env.get("PATH", "").split(":") if p]))
    orca = env.get("ORCA_CLI_COMMAND") or os.path.join(ORCA_ROOT, "cli", "bin", "orca")
    env["ORCA_CLI_COMMAND"] = orca if os.path.exists(orca) else "orca"
    for key in STRIP_ENV: env.pop(key, None)
    return env
def run_cmd(cmd, env, timeout=60):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except Exception as exc: return 127, "", str(exc)
def run_json(cmd, env, what, timeout=60):
    rc, out, err = run_cmd(cmd, env, timeout)
    if rc != 0: raise CollectionError("%s failed rc=%d: %s" % (what, rc, (err or out).strip()[:300]))
    try: doc = json.loads(out)
    except Exception as exc: raise CollectionError("%s invalid JSON: %s" % (what, exc))
    if not isinstance(doc, dict) or doc.get("ok") is not True or not isinstance(doc.get("result"), dict): raise CollectionError("%s bad response" % what)
    return doc["result"]
def ts_ms(value):
    if value is None or isinstance(value, bool): return None
    if isinstance(value, (int, float)): return int(value) if value > 0 else None
    text = str(value).strip()
    if not text: return None
    try:
        stamp = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return int(stamp.timestamp() * 1000) or None
    except Exception: return None
def fetch_workers(orca, env, state):
    rows, cursor, seen = [], None, set()
    for _ in range(MAX_LIST_PAGES):
        cmd = [orca, "orchestration", "worker-list", "--terminal-state", state, "--limit", "100", "--json"] + (["--cursor", cursor] if cursor else [])
        res = run_json(cmd, env, "worker-list:" + state)
        if not isinstance(res.get("workers"), list) or not isinstance(res.get("scope"), dict) or res["scope"].get("source") != "all": raise CollectionError("worker-list:%s bad rows or scope" % state)
        rows.extend(res["workers"]); cursor = res.get("nextCursor")
        if not cursor: return rows
        if cursor in seen: raise CollectionError("worker-list:%s cursor loop" % state)
        seen.add(cursor)
    raise CollectionError("worker-list:%s pages exceeded" % state)
def collect_memory(orca, env):
    res = run_json([orca, "diagnostics", "memory", "--json"], env, "diagnostics memory"); worktrees = res.get("worktrees")
    if not isinstance(worktrees, list): raise CollectionError("diagnostics memory missing worktrees")
    seen, total = set(), 0
    for wt in worktrees:
        for chat in (wt.get("chats") or []) if isinstance(wt, dict) else []:
            if isinstance(chat, dict) and chat.get("agent") == "claude":
                key = str(chat.get("agentSessionId") or "") or "%s:%s" % (wt.get("worktreeId"), chat.get("name"))
                if key not in seen: seen.add(key); total += int(chat.get("memory") or 0)
    return {"claude_procs": len(seen), "claude_rss_mb": round(total / 1048576.0, 1)}
def collect_worktrees(orca, env):
    res = run_json([orca, "worktree", "ps", "--json", "--limit", "100000"], env, "worktree ps")
    worktrees, total = res.get("worktrees"), res.get("totalCount")
    if not isinstance(worktrees, list) or res.get("truncated") is True or (isinstance(total, int) and total > len(worktrees)): raise CollectionError("worktree ps invalid or truncated")
    paths, working = {}, set()
    for wt in worktrees:
        if not isinstance(wt, dict): continue
        wid, path = str(wt.get("worktreeId") or ""), str(wt.get("path") or ""); wid and paths.update({wid: path})
        origin, wt_working = str((wt.get("botOwner") or {}).get("originChatSessionId") or "").strip(), False
        for agent in wt.get("agents") or []:
            if not isinstance(agent, dict): continue
            states = [str(agent.get("state") or "").lower(), str((agent.get("activity") or {}).get("status") or "").lower(), str((agent.get("mainAgent") or {}).get("state") or "").lower()]
            if any(st in WORKING_STATES for st in states):
                wt_working = True; sid = str(agent.get("orcaSessionId") or "").strip(); sid and working.add(sid)
                match = PARENT_SESSION_RE.search(str(agent.get("parentPaneKey") or "")); match and working.add(match.group(1))
        if wt_working and origin: working.add(origin)
    return {"worktree_paths": paths, "working_sessions": sorted(working)}
def collect_bots(orca, env):
    res = run_json([orca, "bot", "list", "--json"], env, "bot list")
    bots = res.get("bots")
    if not isinstance(bots, list) or res.get("unreachable"): raise CollectionError("bot list invalid or unreachable")
    all_ids, home_ids = set(), set()
    for bot in bots:
        name = str(bot.get("name") or "").strip() if isinstance(bot, dict) else ""
        if not name: continue
        chats = run_json([orca, "bot", "chats", "--all", "--bot", name, "--json"], env, "bot chats:" + name).get("chats")
        if not isinstance(chats, list): raise CollectionError("bot chats missing list for " + name)
        for chat in chats:
            if isinstance(chat, dict) and chat.get("id"):
                cid = str(chat["id"]); all_ids.add(cid); home_ids.update([cid] if chat.get("home") is True else [])
    return {"all_bot_chat_ids": sorted(all_ids), "home_chat_ids": sorted(home_ids)}
def collect_automations(orca, env):
    autos = run_json([orca, "automations", "list", "--json"], env, "automations list").get("automations")
    if not isinstance(autos, list): raise CollectionError("automations list missing automations")
    out = set()
    for auto in autos:
        if isinstance(auto, dict) and auto.get("enabled") is True:
            out.update(value.strip() for value in re.findall(r'"sessionId"\s*:\s*"([^"]+)"', json.dumps(auto)) if value.strip())
    return {"enabled_automation_sessions": sorted(out)}
def collect_shows(orca, env, workers):
    for row in workers:
        if not isinstance(row, dict) or row.get("liveness") != "live" or row.get("state") not in TERMINAL_STATES: continue
        if not str(row.get("terminal") or "").strip(): continue
        if not (did := str(row.get("dispatchId") or "").strip()): raise CollectionError("worker-list row missing dispatchId")
        row["show"] = run_json([orca, "orchestration", "worker-show", "--dispatch", did, "--json"], env, "worker-show:" + did)
    return workers
NODE_SNAPSHOT = r"""
const { DatabaseSync } = require("node:sqlite"), root = process.argv[1];
const open = (p) => { const db = new DatabaseSync(p, { readOnly: true }); db.exec("PRAGMA query_only = ON; PRAGMA busy_timeout = 2000;"); return db; };
const o = open(root + "/orchestration.db"), resources = {}, contexts = {}, active = new Set(), unread = new Set(), req = new Set();
for (const r of o.prepare("SELECT owner_dispatch_id, ownership_state, release_state, retained_reason, auto_release_at, terminal_handle, updated_at FROM worker_terminal_resources").all()) resources[r.owner_dispatch_id] = r;
for (const r of o.prepare("SELECT id, status, assignee_orca_session_id, completed_at, progress_updated_at, last_heartbeat_at FROM dispatch_contexts").all()) { contexts[r.id] = r; if ((r.status === "pending" || r.status === "dispatched") && r.assignee_orca_session_id) active.add(r.assignee_orca_session_id); }
for (const r of o.prepare("SELECT to_handle FROM messages WHERE read = 0").all()) { if (r.to_handle) unread.add(r.to_handle); }
for (const r of o.prepare("SELECT r.from_handle AS fh, m.to_handle AS th FROM open_bot_requests r LEFT JOIN messages m ON m.id = r.message_id").all()) { if (r.fh) req.add(r.fh); if (r.th) req.add(r.th); }
const openTasks = o.prepare("SELECT id FROM tasks WHERE status IN ('pending','ready','dispatched','blocked')").all().map((r) => r.id); o.close();
const a = open(root + "/agent-session-domain.db"), sessions = {};
for (const r of a.prepare("SELECT session_id, record_json FROM agent_session_records").all()) { const rec = JSON.parse(r.record_json || "{}"), lt = rec.lastTurn && typeof rec.lastTurn === "object" ? rec.lastTurn : {}; sessions[r.session_id] = { state: lt.state === undefined ? null : String(lt.state), at: typeof lt.at === "number" ? lt.at : null }; }
a.close();
const b = open(root + "/bot-items.sqlite"), openItems = b.prepare("SELECT DISTINCT chat_id FROM items WHERE status NOT IN ('done','canceled')").all().map((r) => r.chat_id).filter(Boolean); b.close();
process.stdout.write(JSON.stringify({ resources, contexts, active_dispatch_sessions: [...active], unread_mail_targets: [...unread], open_request_handles: [...req], open_tasks: openTasks, sessions, open_item_chat_ids: openItems }));
"""
def collect_db_snapshot(env):
    rc, out, err = run_cmd(["node", "-e", NODE_SNAPSHOT, ORCA_ROOT], env, timeout=30)
    if rc != 0: raise CollectionError("node:sqlite snapshot failed rc=%d: %s" % (rc, (err or out).strip()[:300]))
    try: data = json.loads(out)
    except Exception as exc: raise CollectionError("node:sqlite snapshot invalid JSON: %s" % exc)
    needed = ("resources", "contexts", "active_dispatch_sessions", "unread_mail_targets", "open_request_handles", "open_tasks", "sessions", "open_item_chat_ids")
    if not isinstance(data, dict) or any(key not in data for key in needed): raise CollectionError("node:sqlite snapshot missing keys")
    return data
def collect_snapshot():
    env = build_env(); orca = env["ORCA_CLI_COMMAND"]; workers, counts = [], {}
    for state in ("reclaimable", "retained"): rows = fetch_workers(orca, env, state); counts[state] = len(rows); workers.extend(rows)
    for state in ("active", "release_unknown"): counts[state] = len(fetch_workers(orca, env, state))
    collect_shows(orca, env, workers)
    snap = {}
    for part in (collect_worktrees(orca, env), collect_bots(orca, env), collect_automations(orca, env), collect_db_snapshot(env)): snap.update(part)
    return {"workers": workers, "snapshot": snap, "worker_list_counts": counts, "memory": collect_memory(orca, env), "env": env, "orca": orca}
def probe_workspace(workspace, worktree_paths, env):
    ws = str(workspace or "")
    if not ws: return "missing_path"
    if ws.startswith("folder:"): return "non_git"
    path = worktree_paths.get(ws) or (ws.split("::", 1)[1] if "::" in ws else "")
    if not path or not os.path.exists(path): return "missing_path"
    gitenv = dict(env, GIT_OPTIONAL_LOCKS="0")
    rc, out, _ = run_cmd(["git", "--no-optional-locks", "-C", path, "rev-parse", "--is-inside-work-tree"], gitenv, timeout=10)
    if rc != 0 or out.strip().lower() != "true": return "non_git"
    rc, out, _ = run_cmd(["git", "--no-optional-locks", "-C", path, "status", "--porcelain=v1", "--untracked-files=normal"], gitenv, timeout=10)
    return "dirty" if rc != 0 or out.strip() else "clean"
def evaluate_candidates(workers, snap, now_ms, idle_minutes, overdue_grace_minutes, workspace_probe):
    resources, contexts, sessions = snap.get("resources") or {}, snap.get("contexts") or {}, snap.get("sessions") or {}
    open_tasks, active_sessions = set(snap.get("open_tasks") or []), set(snap.get("active_dispatch_sessions") or [])
    working_sessions = set(snap.get("working_sessions") or []); bot_chats = set(snap.get("all_bot_chat_ids") or []) | set(snap.get("home_chat_ids") or [])
    open_items, automations = set(snap.get("open_item_chat_ids") or []), set(snap.get("enabled_automation_sessions") or [])
    handles = set(snap.get("unread_mail_targets") or []) | set(snap.get("open_request_handles") or [])
    decisions = []
    for row in workers:
        if not isinstance(row, dict): continue
        merged = dict(row); show = row.get("show"); isinstance(show, dict) and merged.update(show)
        did = str(merged.get("dispatchId") or row.get("dispatchId") or "")
        ctx = contexts.get(did) or {}; sid = str(ctx.get("assignee_orca_session_id") or "").strip(); rec = sessions.get(sid) or {}; res = resources.get(did)
        workspaces, state, live = merged.get("workspace") or row.get("workspace"), merged.get("state"), merged.get("liveness")
        reason = next((code for cond, code in (
            (not isinstance(show, dict) and state not in TERMINAL_STATES, "protected:not_settled"),
            (isinstance(show, dict) and (state not in TERMINAL_STATES or show.get("stage") != "settled"), "protected:not_settled"),
            (live != "live", "skip:not_live"),
            (not isinstance(show, dict) and not str(merged.get("terminal") or "").strip(), "skip:missing_terminal"),
            (not isinstance(show, dict), "protected:show_missing"),
            (merged.get("activity") == "working", "protected:activity_working"),
            (isinstance(show, dict) and show.get("handedOnTo"), "protected:handed_on"),
            (merged.get("taskId") and str(merged.get("taskId")) in open_tasks, "protected:open_task"),
            (not sid, "protected:unknown_session"), (sid in active_sessions, "protected:session_reused_active"),
            (sid in working_sessions, "protected:worktree_working"), (rec.get("state") == "open", "protected:open_turn"),
            (str(merged.get("waitingOnHuman")).lower() in ("true", "yes"), "protected:waiting_on_human"),
            (not isinstance(res, dict) or res.get("ownership_state") != "owned", "protected:not_owned"),
            (isinstance(res, dict) and res.get("retained_reason") in ("user_kept", "user_requested"), "protected:user_kept"),
            (sid in bot_chats, "protected:bot_chat"), (sid in open_items, "protected:open_item_chat"),
            (sid in automations, "protected:active_automation"),
            (("dispatch:" + did) in handles or ("orca_session_id:" + sid) in handles, "protected:unread_or_open_request"),
        ) if cond), None)
        idle_min = check = None
        if reason is None:
            stamps = [s for s in [ts_ms(rec.get("at"))] + [ts_ms(ctx.get(k)) for k in ("completed_at", "progress_updated_at", "last_heartbeat_at")] if s]
            if not stamps: reason = "protected:unknown_idle_time"
            else:
                idle_min = round(min((now_ms - s) / 60000.0 for s in stamps), 2)
                auto_ms = ts_ms(merged.get("autoReleaseAt") or row.get("autoReleaseAt") or res.get("auto_release_at"))
                overdue = merged.get("terminalState") == "reclaimable" and auto_ms is not None and now_ms >= auto_ms + overdue_grace_minutes * 60000.0 and idle_min >= 2.0
                reason = "reap:idle_settled" if idle_min >= idle_minutes else "reap:reclaimable_overdue" if overdue else "skip:recent_idle"
                if reason.startswith("reap:"):
                    check = workspace_probe(workspaces) if workspace_probe else "error"
                    if check not in ("non_git", "missing_path", "clean"): reason = "protected:dirty_worktree"
        item = {"dispatchId": did, "taskId": merged.get("taskId"), "state": state, "liveness": live, "terminalState": merged.get("terminalState"), "workspace": workspaces, "reason": reason}
        item.update({k: v for k, v in (("idle_minutes", idle_min), ("workspace_check", check)) if v is not None}); decisions.append(item)
    return decisions
def release_worker(orca, env, dispatch_id):
    rc, out, err = run_cmd([orca, "orchestration", "worker-release", "--dispatch", dispatch_id, "--json"], env, timeout=60)
    try: doc = json.loads(out) if out.strip() else None
    except Exception: doc = None
    if isinstance(doc, dict):
        res = doc.get("result") if isinstance(doc.get("result"), dict) else doc; state = str((res or {}).get("state") or "").strip()
        if rc == 0 and state in ("released", "already_released", "retained"): return state, str((res or {}).get("reason") or "")
        if state == "release_pending": return "retained", "release_pending"
        return "error", "rc=%d state=%s %s" % (rc, state or "-", (err or "").strip()[:160])
    return "error", "rc=%d %s" % (rc, (err or out).strip()[:200])
def summarize(mode, args, decisions, counts, memory_before):
    reasons = {}
    for item in decisions: reasons[item["reason"]] = reasons.get(item["reason"], 0) + 1
    reaps = [item for item in decisions if item["reason"].startswith("reap:")]
    limit = max(0, args.max_reap)
    return {"generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "mode": mode, "ok": True,
            "parameters": {"idle_minutes": args.idle_minutes, "overdue_grace_minutes": args.overdue_grace_minutes, "max_reap": args.max_reap},
            "worker_list_counts": counts, "total_candidates": len(decisions), "reason_counts": reasons,
            "reap_planned": reaps[:limit], "deferred_max_reap": reaps[limit:], "decisions": decisions, "actions": [],
            "memory_before": memory_before, "memory_after": None, "memory_delta": None, "errors": []}
def render_text(result):
    return "[reap_idle_workers] mode=%s ok=%s candidates=%d reasons=%s reap=%s deferred=%d memory=%s->%s actions=%s errors=%s" % (result["mode"], result["ok"], result["total_candidates"], json.dumps(result["reason_counts"], ensure_ascii=False, sort_keys=True), json.dumps([item["dispatchId"] for item in result["reap_planned"]]), len(result["deferred_max_reap"]), json.dumps(result.get("memory_before"), ensure_ascii=False), json.dumps(result.get("memory_after"), ensure_ascii=False), json.dumps(result["actions"], ensure_ascii=False), json.dumps(result["errors"], ensure_ascii=False))
def main(argv=None):
    parser = argparse.ArgumentParser(description="Reap settled idle Orca workers (dry-run is default).")
    group = parser.add_mutually_exclusive_group(); group.add_argument("--dry-run", action="store_true", help="Read-only plan (default)"); group.add_argument("--live", action="store_true", help="Release selected workers and write JSONL")
    parser.add_argument("--idle-minutes", type=float, default=30.0); parser.add_argument("--overdue-grace-minutes", type=float, default=5.0); parser.add_argument("--max-reap", type=int, default=20)
    parser.add_argument("--jsonl", default=None); parser.add_argument("--json", action="store_true"); parser.add_argument("--lock-file", default=DEFAULT_LOCK); parser.add_argument("--replay-file", default=None)
    args = parser.parse_args(argv); live = bool(args.live); mode = "replay" if args.replay_file else ("live" if live else "dry-run")
    if (args.replay_file and live) or args.max_reap < 0 or args.idle_minutes < 0 or args.overdue_grace_minutes < 0: sys.stderr.write("[reap_idle_workers] invalid arguments\n"); return 1
    lock_fp = None
    if not args.replay_file:
        try: os.makedirs(os.path.dirname(os.path.abspath(args.lock_file)) or ".", exist_ok=True); lock_fp = open(args.lock_file, "a+", encoding="utf-8"); fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: sys.stdout.write((json.dumps({"ok": True, "skipped_locked": True, "mode": mode, "lock_file": args.lock_file}, ensure_ascii=False) if args.json else "[reap_idle_workers] lock held; skipping") + "\n"); return 0
        except Exception as exc: sys.stderr.write("[reap_idle_workers] cannot open lock %s: %s\n" % (args.lock_file, exc)); return 1
    try:
        env = orca = None
        if args.replay_file:
            try:
                with open(args.replay_file, "r", encoding="utf-8") as fh: replay = json.load(fh)
            except Exception as exc: sys.stderr.write("[reap_idle_workers] cannot read replay file: %s\n" % exc); return 1
            workers, snap = replay.get("workers") or [], replay.get("snapshot") or {}; counts, mem_before = replay.get("worker_list_counts") or {}, replay.get("memory_before")
            now_ms, status_map = int(replay.get("now_ms") or time.time() * 1000), snap.get("workspace_status") or {}
            probe = lambda ws, m=status_map: "missing_path" if not str(ws or "") else ("non_git" if str(ws).startswith("folder:") else str(m.get(str(ws), "error")))
        else:
            try: collected = collect_snapshot()
            except CollectionError as exc:
                if args.json: sys.stdout.write(json.dumps({"ok": False, "mode": mode, "error": str(exc)}, ensure_ascii=False) + "\n")
                sys.stderr.write("[reap_idle_workers] collection failed (fail-closed): %s\n" % exc); return 1
            workers, snap, counts = collected["workers"], collected["snapshot"], collected["worker_list_counts"]; mem_before, env, orca = collected["memory"], collected["env"], collected["orca"]
            now_ms, worktree_paths = int(time.time() * 1000), snap.get("worktree_paths") or {}
            probe = lambda ws: probe_workspace(str(ws or ""), worktree_paths, env)
        result = summarize(mode, args, evaluate_candidates(workers, snap, now_ms, args.idle_minutes, args.overdue_grace_minutes, probe), counts, mem_before)
        if live:
            for candidate in result["reap_planned"]:
                status, detail = release_worker(orca, env, candidate["dispatchId"])
                result["actions"].append({"dispatchId": candidate["dispatchId"], "status": status, "detail": detail}); status == "error" and result["errors"].append("release_failed:%s:%s" % (candidate["dispatchId"], detail[:120]))
            try:
                mem_after = collect_memory(orca, env); result["memory_after"] = mem_after
                if isinstance(mem_before, dict): result["memory_delta"] = {"claude_procs": mem_after["claude_procs"] - int(mem_before.get("claude_procs") or 0), "claude_rss_mb": round(mem_after["claude_rss_mb"] - float(mem_before.get("claude_rss_mb") or 0.0), 1)}
            except CollectionError as exc: result["errors"].append("memory_after:" + str(exc))
        result["ok"] = not result["errors"]; jsonl_path = args.jsonl or (DEFAULT_JSONL if live else None)
        if jsonl_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(jsonl_path)) or ".", exist_ok=True)
                with open(jsonl_path, "a", encoding="utf-8") as fh: fh.write(json.dumps(result, ensure_ascii=False) + "\n")
            except Exception as exc: result["errors"].append("jsonl:" + str(exc))
        result["ok"] = not result["errors"]
        sys.stdout.write((json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_text(result)) + "\n")
        return 0 if result["ok"] else 1
    finally:
        if lock_fp is not None: lock_fp.close()
if __name__ == "__main__":
    sys.exit(main())
