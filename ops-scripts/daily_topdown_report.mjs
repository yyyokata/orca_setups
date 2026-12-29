#!/usr/bin/env node
// Item 244: Top-Down daily ops report. Top = magpie usage CSV; Down = Orca native FKs only.
import { spawn } from 'node:child_process';
import { DatabaseSync } from 'node:sqlite';
import readline from 'node:readline';
import fs from 'node:fs'; import os from 'node:os'; import path from 'node:path';

const ORCA = process.env.ORCA_ROOT || path.join(os.homedir(), '.orca');
const dbErrors = [];
const PROFILE_PATH = process.env.ORCA_LOCAL_PROFILE || path.join(os.homedir(), '.orca', 'local-profile.json');
let PROFILE = {};
try { if (fs.existsSync(PROFILE_PATH)) PROFILE = JSON.parse(fs.readFileSync(PROFILE_PATH, 'utf8')) || {}; }
catch (e) { dbErrors.push(`local-profile.json: ${e.message}`); }
const PROVIDER_LABELS = PROFILE.provider_labels && typeof PROFILE.provider_labels === 'object' ? PROFILE.provider_labels : {};
const MAGPIE = process.env.MAGPIE_BIN || [PROFILE.collect?.magpie, PROFILE.calibrate?.magpie].find((p) => p && fs.existsSync(p)) || (fs.existsSync('magpie.com') ? 'magpie.com' : 'magpie');
const BUCKETS = ['automation_ops', 'item_direct', 'coordinator_shared', 'adhoc_or_unknown'];
const argv = process.argv.slice(2), arg = (k, d = '') => { const i = argv.indexOf(k); return i >= 0 ? (argv[i + 1] ?? d) : d; };
const DATE_ARG = arg('--date', ''), RANGE_ARG = arg('--range', 'today'), OUT = arg('--out', '');
const TEL = arg('--telemetry', process.env.OPS_TELEMETRY_PATH || path.join(ORCA, 'state', 'ops_telemetry.jsonl')), AS_JSON = argv.includes('--json');
const ARCHIVE_DIR = PROFILE.stage1?.archive_dir || (PROFILE.utility_bot_dir ? path.join(PROFILE.utility_bot_dir, 'memory', 'archive') : path.join(ORCA, 'bots', 'bot-4', 'memory', 'archive'));
const CRON_EFF = arg('--cron-eff', process.env.CRON_EFF_LOG || path.join(ARCHIVE_DIR, 'cron-effectiveness.log'));
const SHADOW = arg('--shadow', process.env.PREP_SHADOW_PATH || path.join(ORCA, 'state', 'prep_v2_shadow.jsonl'));
const REV_DISP = arg('--review-dispatches', process.env.ORCA_REVIEW_DISPATCHES || path.join(ORCA, 'state', 'review_dispatches.json'));
const PROJECTS_DIR = arg('--projects-dir', process.env.CLAUDE_PROJECTS_DIR || path.join(os.homedir(), '.claude', 'projects'));
const MODEL_ALIASES = PROFILE.model_aliases && typeof PROFILE.model_aliases === 'object' ? PROFILE.model_aliases : {};
const pad = (n) => String(n).padStart(2, '0'), ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const fmtLocalTs = (ms) => { const d = new Date(ms); return `${ymd(d)} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
if (DATE_ARG && !/^\d{4}-\d{2}-\d{2}$/.test(DATE_ARG)) { console.error(`invalid --date: ${DATE_ARG}`); process.exit(2); }
if (!DATE_ARG && !['today', 'yesterday', '7d'].includes(RANGE_ARG)) { console.error(`invalid --range: ${RANGE_ARG}`); process.exit(2); }
const now = new Date(), dayStart = (d) => new Date(now.getFullYear(), now.getMonth(), now.getDate() + d).getTime();
const t0 = dayStart(0); let RANGE, ROW_WIN = null, TEL_WIN, IS_TODAY = false;
if (DATE_ARG) {
  const [y, m, d] = DATE_ARG.split('-').map(Number), start = new Date(y, m - 1, d), end = new Date(y, m - 1, d + 1);
  if (ymd(start) !== DATE_ARG) { console.error(`invalid --date: ${DATE_ARG}`); process.exit(2); }
  RANGE = DATE_ARG; IS_TODAY = DATE_ARG === ymd(now); ROW_WIN = [start.getTime(), end.getTime()]; TEL_WIN = ROW_WIN;
} else {
  RANGE = RANGE_ARG; IS_TODAY = RANGE === 'today';
  TEL_WIN = RANGE === 'today' ? [t0, dayStart(1)] : RANGE === 'yesterday' ? [dayStart(-1), t0] : [now.getTime() - 7 * 86400000, now.getTime() + 86400000];
  if (RANGE === 'today' || RANGE === 'yesterday') ROW_WIN = TEL_WIN;
}

const num = (v) => { const n = Number(v); return Number.isFinite(n) ? n : 0; };
const nowMs = now.getTime(), winCap = Math.min(nowMs, TEL_WIN[1]);
const parseUtc = (s) => (!s || typeof s !== 'string') ? NaN : Date.parse(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(s) ? s.replace(' ', 'T') + 'Z' : s);
function mergeLen(ivs) {
  if (!ivs.length) return 0;
  ivs.sort((a, b) => a[0] - b[0]);
  let tot = 0, cs = ivs[0][0], ce = ivs[0][1];
  for (let i = 1; i < ivs.length; i++) {
    const [s, e] = ivs[i];
    if (s <= ce) { if (e > ce) ce = e; } else { tot += ce - cs; cs = s; ce = e; }
  }
  return tot + (ce - cs);
}
const qtile = (sorted, p) => (sorted.length ? sorted[Math.min(sorted.length - 1, Math.max(0, Math.ceil(sorted.length * p) - 1))] : 0);
const dur = (ms) => (ms <= 0 ? '0s' : ms < 60000 ? `${(ms / 1000).toFixed(1)}s` : ms < 3600000 ? `${(ms / 60000).toFixed(1)}m` : `${(ms / 3600000).toFixed(1)}h`);
function parseQuoted(line) {
  const out = []; let i = 0, n = line.length;
  while (i < n) {
    if (line[i] === '"') {
      let j = i + 1, buf = '';
      for (;;) { const k = line.indexOf('"', j); if (k < 0) { buf += line.slice(j); j = n; break; } buf += line.slice(j, k); if (line[k + 1] === '"') { buf += '"'; j = k + 2; } else { j = k + 1; break; } }
      out.push(buf); i = j; if (i < n && line[i] === ',') i++; else break;
    } else { const k = line.indexOf(',', i); if (k < 0) { out.push(line.slice(i)); break; } out.push(line.slice(i, k)); i = k + 1; }
  }
  if (line.endsWith(',')) out.push('');
  return out;
}
function parseLine(line) { return line.includes('"') ? parseQuoted(line) : line.split(','); }
function scanQuoteState(line, q) {
  for (let i = 0; i < line.length;) {
    const k = line.indexOf('"', i); if (k < 0) break;
    if (!q) { q = true; i = k + 1; } else if (line[k + 1] === '"') i = k + 2; else { q = false; i = k + 1; }
  }
  return q;
}
function wslInteropCandidates() {
  const out = process.env.WSL_INTEROP ? [process.env.WSL_INTEROP] : [];
  try {
    const ents = fs.readdirSync('/run/WSL').filter((f) => f.endsWith('_interop') && f !== '1_interop').map((f) => {
      const p = `/run/WSL/${f}`; let mt = 0; try { mt = fs.statSync(p).mtimeMs; } catch (e) { /* ignore */ } return { p, mt };
    }).sort((a, b) => b.mt - a.mt);
    for (const e of ents) if (!out.includes(e.p)) out.push(e.p);
  } catch (e) { /* non-WSL or no /run/WSL */ }
  return out.length ? out : [''];
}
function streamCsv(csvArgs, onLine) {
  const label = csvArgs.join(' ');
  const interops = wslInteropCandidates();
  return new Promise((resolve, reject) => {
    let attempt = 0, iIdx = 0;
    const maxAttempts = Math.min(Math.max(3, interops.length), 12), deadline = Date.now() + 120000;
    const scheduleRetry = (fn, fast) => setTimeout(fn, fast ? 150 : attempt * 1000);
    const run = () => {
      attempt++;
      const env = interops[iIdx] ? { ...process.env, WSL_INTEROP: interops[iIdx] } : process.env;
      let child;
      try { child = spawn(MAGPIE, ['usage', '--csv', ...csvArgs], { stdio: ['ignore', 'pipe', 'pipe'], env }); }
      catch (e) {
        if (attempt < maxAttempts && Date.now() < deadline) {
          if (iIdx + 1 < interops.length) iIdx++;
          return scheduleRetry(run, e?.code === 'ENOEXEC');
        }
        return reject(e);
      }
      let stderr = '', linesSeen = 0, finished = false, timedOut = false, streamErr = null;
      const timer = setTimeout(() => { timedOut = true; child.kill('SIGKILL'); }, Math.max(5000, Math.min(45000, deadline - Date.now())));
      const rl = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
      const finish = (err) => { if (finished) return; finished = true; clearTimeout(timer); try { rl.close(); } catch (e) { noteErr('csv readline close', e); } err ? reject(err) : resolve(); };
      const retry = (errCode = '') => {
        if (attempt < maxAttempts && linesSeen === 0 && Date.now() < deadline) {
          finished = true; clearTimeout(timer); try { rl.close(); } catch (e) { noteErr('csv retry close', e); }
          const fast = errCode === 'ENOEXEC' || /UtilAcceptVsock|accept4 failed/i.test(stderr);
          if (iIdx + 1 < interops.length) iIdx++;
          scheduleRetry(run, fast);
          return true;
        }
        return false;
      };
      rl.on('line', (line) => { if (finished) return; linesSeen++; try { onLine(line); } catch (e) { streamErr = e; child.kill('SIGKILL'); } });
      child.stderr.on('data', (d) => { if (stderr.length < 4000) stderr += d.toString(); });
      child.on('error', (e) => { if (!finished && !retry(e?.code || '')) finish(new Error(`magpie usage --csv ${label} failed: ${e.message}`)); });
      child.on('close', (code, signal) => {
        if (finished) return;
        if (streamErr) return finish(streamErr);
        if (timedOut || code !== 0) return retry() || finish(new Error(`magpie usage --csv ${label} failed (${timedOut ? 'timeout 45000ms' : `rc=${code ?? signal}`}): ${stderr.trim().slice(0, 500)}`));
        finish(null);
      });
    };
    run();
  });
}

const provMap = new Map(), created = new Map(), labels = new Map(), automation = new Set(), homes = new Set();
const parents = new Map(), sessionUids = new Map(), chatUids = new Map(), dispatchLinks = new Map(), itemMeta = new Map();
const sessDir = new Map(), sessWs = new Map(), botById = new Map(), botByHome = new Map(), botByDir = new Map(), botByWs = new Map();
const dispatchesByCreator = new Map(), dispatchMeta = new Map(), dispatchTimeline = new Map(), dispatchById = new Map(), autoNameById = new Map(), autoNameBySid = new Map();
const rawTurns = [], winItems = [], itemEventsByUid = new Map(), callsBySid = new Map(), broadcastMsgs = [];
const addSet = (m, k, v) => { if (!k || !v) return; if (!m.has(k)) m.set(k, new Set()); m.get(k).add(v); };
const noteErr = (scope, e) => dbErrors.push(`${scope}: ${e && e.message ? e.message : String(e)}`);
function withDb(name, file, fn) {
  let db; try { db = new DatabaseSync(file, { readOnly: true }); db.exec('PRAGMA busy_timeout = 5000'); } catch (e) { noteErr(`open ${name}`, e); return; }
  try { fn(db); } catch (e) { noteErr(`${name} query`, e); } finally { try { db.close(); } catch (e) { noteErr(`close ${name}`, e); } }
}
const BCAST_DEV_EXCL_RE = /整改|脚本化|验收|测试|实测|验证|提速|降本|优化|改造|修复/;
withDb('agent-session-domain.db', path.join(ORCA, 'agent-session-domain.db'), (db) => {
  const bcastSids = [];
  for (const r of db.prepare('SELECT session_id, record_json FROM agent_session_records').all()) {
    let j; try { j = JSON.parse(r.record_json); } catch (e) { noteErr('agent_session_records json', e); continue; }
    const ct = num(j.createdAt);
    created.set(r.session_id, ct); if (j.conversationName) labels.set(r.session_id, String(j.conversationName));
    if (j.launchDirectory) sessDir.set(r.session_id, String(j.launchDirectory));
    if (j.location?.workspaceId) sessWs.set(r.session_id, String(j.location.workspaceId));
    for (const l of j.providerHandleChain || []) if (l?.handle?.sessionId) provMap.set(l.handle.sessionId, r.session_id);
    const cName = String(j.conversationName || '').trim();
    if (ct >= TEL_WIN[0] && ct < TEL_WIN[1] && !BCAST_DEV_EXCL_RE.test(cName) && (/^\d{1,2}:\d{2}\s*全队事务播报/.test(cName) || /全队事务播报|定时播报|事务播报/.test(cName))) {
      bcastSids.push({ sid: r.session_id, name: cName, ct });
    }
  }
  bcastSids.sort((a, b) => a.ct - b.ct);
  const bStmt = db.prepare("SELECT payload_json FROM journal_items WHERE session_id = ? AND kind = 'message' AND json_extract(payload_json, '$.body.role') = 'assistant' ORDER BY sequence ASC LIMIT 3");
  for (const b of bcastSids) {
    for (const row of bStmt.all(b.sid)) {
      let o; try { o = JSON.parse(row.payload_json); } catch (e) { continue; }
      const txt = (o?.body?.blocks || []).filter((x) => x && x.type === 'text' && x.text).map((x) => x.text).join('\n');
      if (txt.length >= 80) { broadcastMsgs.push({ ...b, text: txt }); break; }
    }
  }
  const subByProv = new Map(), subByItem = new Map();
  for (const a of db.prepare('SELECT session_id, epoch, item_id, provider_item_id, submitted_at, queued FROM journal_submission_attempts WHERE current = 1 AND submitted_at >= ? AND submitted_at < ?').all(TEL_WIN[0] - 7 * 86400000, TEL_WIN[1])) {
    const info = { submitted_at: a.submitted_at, queued: Boolean(a.queued) };
    if (a.provider_item_id) subByProv.set(`${a.session_id}|${a.epoch}|${a.provider_item_id}`, info);
    if (a.item_id) subByItem.set(`${a.session_id}|${a.epoch}|${a.item_id}`, info);
  }
  for (const r of db.prepare('SELECT session_id, epoch, opener_item_id, lifecycle_state, turn_completed_at, payload_json FROM journal_items WHERE turn_marker = 1 AND turn_completed_at >= ? AND turn_completed_at < ?').all(TEL_WIN[0], TEL_WIN[1])) {
    let body = {}; try { body = JSON.parse(r.payload_json)?.body || {}; } catch (e) { noteErr('journal_items json', e); }
    const k = `${r.session_id}|${r.epoch}|${r.opener_item_id || ''}`, a = subByProv.get(k) || subByItem.get(k);
    const reqAt = typeof body.requestedAt === 'number' ? body.requestedAt : NaN;
    const rawStart = a?.submitted_at ?? (Number.isFinite(reqAt) ? reqAt : (typeof body.durationMs === 'number' && body.durationMs >= 0 ? r.turn_completed_at - body.durationMs : body.startedAt));
    if (rawStart == null || r.turn_completed_at == null) continue;
    const s = Math.round(Number(rawStart)), e = Math.round(Number(r.turn_completed_at));
    if (!Number.isFinite(s) || !Number.isFinite(e) || s <= 0 || e < s) continue;
    const execStart = (a?.queued && Number.isFinite(reqAt) && reqAt > s && reqAt <= e) ? Math.round(reqAt) : s;
    rawTurns.push({ sid: r.session_id, s, execStart, e, state: r.lifecycle_state || 'completed' });
  }
});
withDb('bot-items.sqlite', path.join(ORCA, 'bot-items.sqlite'), (db) => {
  const winItemSet = new Set();
  for (const r of db.prepare('SELECT uid, number, owner_bot_id, title, chat_id, status, created_at, closed_at FROM items').all()) {
    itemMeta.set(r.uid, { number: r.number, title: r.title || '' }); addSet(chatUids, r.chat_id, r.uid);
    const createdTs = r.created_at != null ? Math.round(Number(r.created_at)) : NaN;
    if (winCap > TEL_WIN[0] && Number.isFinite(createdTs) && createdTs > 0 && createdTs < winCap) {
      winItemSet.add(r.uid);
      winItems.push({ uid: r.uid, number: r.number, ownerBotId: r.owner_bot_id, title: r.title || '', status: r.status || 'planned', createdAt: createdTs, closedAt: r.closed_at });
    }
  }
  for (const r of db.prepare("SELECT item_uid, ref FROM item_links WHERE kind='dispatch'").all()) addSet(dispatchLinks, r.ref, r.item_uid);
  for (const ev of db.prepare("SELECT item_uid, kind, data, created_at FROM item_events WHERE kind IN ('made', 'status') ORDER BY item_uid, created_at, id").all()) {
    if (!winItemSet.has(ev.item_uid)) continue;
    let arr = itemEventsByUid.get(ev.item_uid); if (!arr) { arr = []; itemEventsByUid.set(ev.item_uid, arr); }
    arr.push(ev);
  }
});
withDb('orchestration.db', path.join(ORCA, 'orchestration.db'), (db) => {
  for (const r of db.prepare("SELECT session_id, automation_id FROM bot_conversation_acts_for WHERE automation_id IS NOT NULL AND automation_id != ''").all()) {
    automation.add(r.session_id);
    if (!autoNameBySid.has(r.session_id)) autoNameBySid.set(r.session_id, r.automation_id);
  }
  const registerDispatch = (w, d, isFallback = false) => {
    if (!w) return;
    const c = d.creator_orca_session_id, title = String(d.task_title || d.display_name || '');
    const specHead = String(d.spec_head || '').split('\n').map((x) => x.trim()).find(Boolean) || '';
    const prev = dispatchMeta.get(w);
    const dispatchIds = prev?.dispatchIds || new Set();
    if (d.id) dispatchIds.add(d.id);
    const ds = parseUtc(d.dispatched_at || d.created_at);
    const dTs = Number.isFinite(ds) ? Math.round(ds) : 0;
    let tl = dispatchTimeline.get(w);
    if (!tl) { tl = []; dispatchTimeline.set(w, tl); }
    if (!d.id || !tl.some((x) => x.id === d.id)) {
      tl.push({
        id: d.id || '',
        ts: dTs,
        title,
        specHead,
        creatorSid: c && c !== w ? c : '',
        followUpOfId: d.follow_up_of_dispatch_id || '',
        retryOfId: d.retry_of_dispatch_id || '',
        isFollowUp: Boolean(d.follow_up_of_dispatch_id),
        isRetry: Boolean(d.retry_of_dispatch_id),
      });
    }
    dispatchMeta.set(w, {
      title: prev?.title ? (title && !prev.title.includes(title) ? `${prev.title} ${title}` : prev.title) : title,
      specHead: prev?.specHead ? (specHead && !prev.specHead.includes(specHead) ? `${prev.specHead} ${specHead}` : prev.specHead) : specHead,
      creatorSid: prev?.creatorSid || (c && c !== w ? c : ''),
      isFollowUp: Boolean(prev?.isFollowUp || d.follow_up_of_dispatch_id),
      isRetry: Boolean(prev?.isRetry || d.retry_of_dispatch_id),
      dispatchIds,
    });
    if (typeof d.origin_ref === 'string' && d.origin_ref.startsWith('bot-item:')) addSet(sessionUids, w, d.origin_ref.slice(9));
    for (const u of dispatchLinks.get(d.id) || []) addSet(sessionUids, w, u);
    if (c && c !== w) {
      if (!parents.has(w)) parents.set(w, c);
      if (!isFallback) {
        if (Number.isFinite(ds)) {
          let arr = dispatchesByCreator.get(c); if (!arr) { arr = []; dispatchesByCreator.set(c, arr); }
          arr.push(dTs);
        }
      }
    }
  };
  for (const d of db.prepare('SELECT d.id, d.assignee_orca_session_id, d.creator_orca_session_id, d.origin_ref, d.created_at, d.dispatched_at, d.follow_up_of_dispatch_id, d.retry_of_dispatch_id, t.task_title, t.display_name, substr(t.spec, 1, 256) AS spec_head FROM dispatch_contexts d LEFT JOIN tasks t ON t.id = d.task_id').all()) {
    dispatchById.set(d.id, d);
    registerDispatch(d.assignee_orca_session_id, d, false);
  }
  for (const r of db.prepare('SELECT origin_dispatch_id, owner_dispatch_id, process_incarnation FROM worker_terminal_resources').all()) {
    const m = String(r.process_incarnation || '').match(/^structured:(.+)$/);
    if (!m) continue;
    const w = m[1];
    if (dispatchMeta.has(w)) continue;
    const d1 = dispatchById.get(r.origin_dispatch_id), d2 = dispatchById.get(r.owner_dispatch_id);
    if (d1) registerDispatch(w, d1, true);
    if (d2 && d2 !== d1) registerDispatch(w, d2, true);
  }
  for (const tl of dispatchTimeline.values()) tl.sort((a, b) => a.ts - b.ts || a.id.localeCompare(b.id));
});
withDb('profile-state.db', path.join(ORCA, 'profiles', 'local-default', 'profile-state.db'), (db) => {
  for (const r of db.prepare("SELECT payload FROM profile_state_documents WHERE domain='bots'").all()) {
    try {
      for (const b of JSON.parse(r.payload) || []) {
        const name = String(b.name || b.id || '');
        if (b.id && name) botById.set(b.id, name);
        if (b.chatSessionId) {
          homes.add(b.chatSessionId);
          if (name) {
            botByHome.set(b.chatSessionId, name);
            if (sessDir.has(b.chatSessionId)) botByDir.set(sessDir.get(b.chatSessionId), name);
            if (sessWs.has(b.chatSessionId)) botByWs.set(sessWs.get(b.chatSessionId), name);
          }
        }
      }
    } catch (e) { noteErr('profile bots payload', e); }
  }
  for (const r of db.prepare("SELECT payload FROM profile_state_documents WHERE domain='automations'").all()) {
    try {
      for (const a of JSON.parse(r.payload) || []) if (a.id && a.name) autoNameById.set(String(a.id), String(a.name));
    } catch (e) { noteErr('profile automations payload', e); }
  }
  for (const r of db.prepare('SELECT payload FROM profile_state_automation_runs').all()) {
    try {
      const j = JSON.parse(r.payload), an = autoNameById.get(String(j.automationId || '')) || String(j.title || j.automationName || j.name || j.automationId || '');
      for (const k of ['chatSessionId', 'terminalSessionId', 'sessionId']) if (j[k]) { automation.add(j[k]); if (an) autoNameBySid.set(j[k], an); }
    } catch (e) { noteErr('automation_runs payload', e); }
  }
});
const botResolved = new Map();
function resolveBot(sid, seen = new Set()) {
  if (!sid) return 'other'; if (botResolved.has(sid)) return botResolved.get(sid); if (seen.has(sid)) return 'other';
  seen.add(sid);
  const creator = dispatchMeta.get(sid)?.creatorSid;
  let out = creator ? resolveBot(creator, seen) : '';
  if (!out || out === 'other') out = botByHome.get(sid) || botByDir.get(sessDir.get(sid)) || botByWs.get(sessWs.get(sid));
  if (!out) { const p = parents.get(sid); out = p ? resolveBot(p, seen) : 'other'; }
  seen.delete(sid); botResolved.set(sid, out); return out;
}
const laPath = path.join(ORCA, 'bot-look-around.json');
if (fs.existsSync(laPath)) { try { const la = JSON.parse(fs.readFileSync(laPath, 'utf8')); for (const b of Object.values(la.bots || {})) { for (const r of b.runs || []) if (r.sessionId) automation.add(r.sessionId); for (const s of b.suggestions || []) if (s.runSessionId) automation.add(s.runSessionId); } } catch (e) { noteErr('bot-look-around.json', e); } }
const resolved = new Map(); let conflicts = 0, freezeConflicts = false;
function resolve(sid, stack = new Set()) {
  if (resolved.has(sid)) return resolved.get(sid); if (stack.has(sid)) return { bucket: 'adhoc_or_unknown', reason: 'cycle' };
  stack.add(sid);
  const du = sessionUids.get(sid) || new Set(), cu = chatUids.get(sid) || new Set(), items = new Set([...du, ...cu]);
  let out;
  if (homes.has(sid)) out = { bucket: 'coordinator_shared', reason: 'bot_home' };
  else if (items.size > 1) { out = { bucket: 'coordinator_shared', reason: 'multi_item_shared' }; if (!freezeConflicts) conflicts++; }
  else if (items.size === 1) out = { bucket: 'item_direct', itemUid: [...items][0], reason: du.size === 1 ? 'worker_item_fk' : 'item_chat' };
  else if (automation.has(sid)) out = { bucket: 'automation_ops', reason: 'automation' };
  else {
    const p = parents.get(sid), pc = p ? resolve(p, stack) : null;
    if (pc?.bucket === 'automation_ops') out = { bucket: 'automation_ops', reason: 'child_of_automation' };
    else if (pc?.bucket === 'item_direct') out = { bucket: 'item_direct', itemUid: pc.itemUid, reason: 'child_of_item' };
    else if (pc?.bucket === 'coordinator_shared') out = { bucket: 'coordinator_shared', reason: 'child_of_coordinator' };
    else out = { bucket: 'adhoc_or_unknown', reason: p ? 'child_of_adhoc' : 'unbound' };
  }
  stack.delete(sid); resolved.set(sid, out); return out;
}
// Load review_dispatches.json once as ground truth for both per-dispatch classifyRole and anti-decay
const revDispAll = new Map();
if (fs.existsSync(REV_DISP)) {
  try {
    const rd = JSON.parse(fs.readFileSync(REV_DISP, 'utf8')) || {};
    for (const [did, ent] of Object.entries(rd)) if (ent && typeof ent === 'object') revDispAll.set(did, ent);
  } catch (e) { noteErr('review_dispatches read', e); }
}
const revRoleFromEntry = (ent, forceR2 = false) => {
  if (!ent) return '';
  const rd = Number(ent.round) || 1;
  const rl = String(ent.role || '').toLowerCase();
  if (rl === 'a3' || rl === 'a4') return (rd >= 2 || forceR2) ? 'Worker:R2+复审' : (rl === 'a4' ? 'Worker:A4终审' : 'Worker:A3初审');
  return '';
};
function lookupRevEntry(did) {
  let cur = did;
  const seen = new Set();
  for (let hop = 0; cur && hop < 8 && !seen.has(cur); hop++) {
    seen.add(cur);
    const ent = revDispAll.get(cur);
    if (ent) return { ent, inherited: hop > 0 };
    const d = dispatchById.get(cur);
    if (!d) break;
    cur = d.follow_up_of_dispatch_id || d.retry_of_dispatch_id || '';
  }
  return null;
}
function dispatchAt(sid, tMs) {
  const tl = dispatchTimeline.get(sid);
  if (!tl || !tl.length) return null;
  if (tl.length === 1 || !Number.isFinite(tMs)) return tl[tl.length - 1];
  let picked = tl[0];
  for (const d of tl) {
    if (d.ts <= tMs + 2000) picked = d;
    else break;
  }
  return picked;
}
const BENCH_RE = /压测|实机|真机|盲测|火焰图|环境准备|沙箱执行|沙箱复验|动态e2e|benchmark|perf[_-]?bench|perf\s*job|gpu\d|mlu\d|trace.*实证|端到端盲测|压力测试|写边界实核|写边界实测|性能实证/;
const EXPLICIT_REV_RE = /\baction:a[34]\b|\ba[34]\b|二审|三审|复审|第[2-9]轮.*审|rerun.*review|终审|初审|盲审|独立审阅|对抗审阅|代码审查|代码审阅|code review|gap sweep|verify|verdict|裁决|主审|增量复核|增量主审/;
const DEV_TOOL_RE = /静态审查|审查输入|审阅工具包|强模型审阅|修复|整改|清零|收敛|补丁|重写|实现|瘦身|编码|开发|部署|发布|按\s*a[34]/;
const stripReviewScope = (s) => String(s || '').toLowerCase().replace(/\b(?:review|scope):[^\]|\s]+/gi, ' ');
function classifyRole(s, dmOverride = null) {
  if (!s.sid) return '未绑定/外部会话';
  if (homes.has(s.sid)) return '协调:Home';
  if (!parents.has(s.sid) && !dispatchMeta.has(s.sid)) {
    const an = autoNameById.get(autoNameBySid.get(s.sid) || '') || autoNameBySid.get(s.sid) || '';
    const txt = `${an} ${s.label || ''}`.toLowerCase();
    const isDigest = /(?:日报|周报|早报|晚报|播报|复盘|daily|digest|summary|brief|(?:daily|weekly)\s+review)/.test(txt) && !/巡检|监控|守望|清理|同步|巡查|canary|patrol|watch|cleanup|sync|audit/.test(txt);
    if (s.bucket === 'automation_ops') return isDigest ? '协调:定时播报' : '协调:周期巡检';
    if (!BCAST_DEV_EXCL_RE.test(txt) && /全队事务播报|定时播报|日报播报|每日全天.*复盘/.test(txt)) return '协调:定时播报';
    return '协调:独立专项';
  }
  const dm = dmOverride || dispatchMeta.get(s.sid);
  const rawTagSrc = `${dm?.title || ''} ${dm?.specHead || ''}`.toLowerCase();
  const dmTitle = stripReviewScope(dm?.title);
  const dmSpec = stripReviewScope(dm?.specHead);
  const tagSrc = `${dmTitle} ${dmSpec}`;
  const clean = stripReviewScope((dm?.title || dm?.specHead) ? `${dm?.title || ''} ${dm?.specHead || ''}` : (s.label || ''));
  const hasExplicitR1 = /\[round:r1\]|\bround\s*[:=]\s*r?1\b/.test(clean);
  const hasR2 = !hasExplicitR1 && /(?:^|[\s\[(|:：,])r[2-9](?=$|[\s\]),|:：])|round\s*[:=]\s*r?[2-9]\b|二审|三审|复审|第[2-9]轮.*审|\bround\s+[2-9]\b|rerun.*review/.test(clean);
  if (dmOverride?.id && !/\baction:a[12]\b/.test(tagSrc)) {
    const hit = lookupRevEntry(dmOverride.id);
    if (hit) {
      const rr = revRoleFromEntry(hit.ent, hit.inherited && hasR2);
      if (rr) return rr;
    }
  } else if (!dmOverride && dm?.dispatchIds) {
    let matchedRev = false, maxRound = 0, hasA4 = false;
    for (const did of dm.dispatchIds) {
      const hit = lookupRevEntry(did);
      if (!hit || !revRoleFromEntry(hit.ent)) continue;
      matchedRev = true;
      const rd = Number(hit.ent.round) || 1;
      if (rd > maxRound) maxRound = rd;
      if (String(hit.ent.role || '').toLowerCase() === 'a4') hasA4 = true;
    }
    if (matchedRev) {
      if (maxRound >= 2) return 'Worker:R2+复审';
      return hasA4 ? 'Worker:A4终审' : 'Worker:A3初审';
    }
  }
  const isReviewNone = /\breview:none\b/i.test(rawTagSrc);
  const isPostApprovalFollowUp = Boolean(dm?.isFollowUp) && /授权推送|推送|建\s*mr|创建\s*mr|合入|部署|上线|收尾|交割|\bpush\b|\bmerge\b/.test(tagSrc) && !/返工|修复|修p[01]|整改|清零|rework/.test(tagSrc);
  const isRework = Boolean((dm?.isFollowUp && !isPostApprovalFollowUp) || dm?.isRetry) || /返工|续修|修复审阅|修p0|修p1|rework|fix\s*p[01]|二改|补改|补齐|整改|清零|收敛/.test(clean);
  const hasExpRev = EXPLICIT_REV_RE.test(clean);
  const hasExplicitCodeReview = /\[review:l[1-3]\]/i.test(rawTagSrc) || /代码审|code review|初审|盲审|终审|独立审阅|对抗审阅|verdict|gap sweep|subject\s*find|独立\s*find/i.test(tagSrc);
  const isReadOnlyFact = /事实包|只读盘点|静态卡/.test(tagSrc);
  const isPerfNonRev = !hasExplicitCodeReview && !isReadOnlyFact && (BENCH_RE.test(tagSrc) || /\b(?:nsys|profiler|benchmark)\b|火焰图|压测|实机|真机/i.test(tagSrc));
  if (dmOverride?.isFollowUp && !hasExplicitCodeReview && !/返工|续修|修复审阅|修p[01]|rework|fix\s*p[01]|二改|补改|整改|清零|收敛/.test(clean) && !DEV_TOOL_RE.test(dmTitle)) {
    const firstDm = dispatchTimeline.get(s.sid)?.[0];
    if (firstDm && firstDm !== dmOverride && classifyRole(s, firstDm) === 'Worker:实机压测/环境/盲测') return 'Worker:实机压测/环境/盲测';
  }
  if (/\baction:a2\b/.test(tagSrc)) {
    if (dmTitle && BENCH_RE.test(dmTitle) && !isRework && !DEV_TOOL_RE.test(dmTitle) && !/原子部署|同步推送|脚本/.test(dmTitle)) return 'Worker:实机压测/环境/盲测';
    return (isRework || (hasR2 && !isPostApprovalFollowUp)) ? 'Worker:A2返工' : 'Worker:A2编码首轮';
  }
  if (/\baction:a1\b/.test(tagSrc)) {
    if (!isReadOnlyFact && dmTitle && BENCH_RE.test(dmTitle)) return 'Worker:实机压测/环境/盲测';
    return 'Worker:A1调研';
  }
  if (/\baction:a4\b/.test(tagSrc)) {
    if (isReviewNone) return 'Worker:A1调研';
    return hasR2 ? 'Worker:R2+复审' : 'Worker:A4终审';
  }
  if (/\baction:a3\b/.test(tagSrc)) {
    if (isPerfNonRev) return 'Worker:实机压测/环境/盲测';
    if (isReviewNone) return 'Worker:A1调研';
    return hasR2 ? 'Worker:R2+复审' : 'Worker:A3初审';
  }
  const isFixOrDev = isRework || DEV_TOOL_RE.test(clean);
  if (!isFixOrDev && !isReviewNone) {
    if (hasR2 && hasExpRev) return 'Worker:R2+复审';
    if (/\ba4\b|终审|核验|verify|verdict|裁决|主审/.test(clean)) return 'Worker:A4终审';
    if (/\ba3\b|初审|盲审|独立审阅|对抗审阅|代码审查|代码审阅|code review|gap sweep|\breview\b|审阅|审查/.test(clean)) return 'Worker:A3初审';
  }
  const benchSrc = dmTitle || clean;
  if (!isFixOrDev && BENCH_RE.test(benchSrc)) return 'Worker:实机压测/环境/盲测';
  if (/\ba1\b|调研|调查|排查|诊断|勘察|探查|只读|研究|分析|取证|静态卡|事实包/.test(clean) && !/\ba2\b|编码|实现|修复|开发|整改/.test(clean)) return 'Worker:A1调研';
  if (isRework || (hasR2 && !isPostApprovalFollowUp)) return 'Worker:A2返工';
  return 'Worker:A2编码首轮';
}
const roleAgg = new Map(), roleBySid = new Map();
const WORKER_ROLES = ['Worker:A1调研', 'Worker:A2编码首轮', 'Worker:A2返工', 'Worker:实机压测/环境/盲测', 'Worker:A3初审', 'Worker:A4终审', 'Worker:R2+复审'];
const workerMatrix = new Map();

const bucketAgg = Object.fromEntries(BUCKETS.map((b) => [b, { cost: 0, calls: 0, badCalls: 0, badCost: 0, sessions: new Set() }])), itemAgg = new Map(), sessAgg = new Map(), modelAgg = new Map(), provAgg = new Map(), badStatus = new Map();
const totals = { cost: 0, calls: 0, input: 0, output: 0, cw: 0, cr: 0, reasoning: 0, badCalls: 0, badCost: 0, err: 0, rej: 0, non200: 0, retry: 0, unmapped: 0 };
let rowCount = 0, mappedRows = 0, emptySession = 0;
const bump = (m, k, r) => { let a = m.get(k); if (!a) { a = { cost: 0, calls: 0, badCalls: 0, badCost: 0, input: 0, cr: 0, cw: 0 }; m.set(k, a); } a.cost += r.cost; a.calls++; a.input += r.input; a.cr += r.cr; a.cw += r.cw; if (r.bad) { a.badCalls++; a.badCost += r.cost; } return a; };
const KEY_COLS = ['time', 'provider', 'model', 'effort', 'input_tokens', 'output_tokens', 'cache_write_tokens', 'cache_read_tokens', 'reasoning_tokens', 'cost_usd', 'status', 'error', 'session', 'rejected', 'tries'];
const OPT_COLS = ['duration_ms', 'ttft_ms'];
const minTurnStart = rawTurns.reduce((m, t) => Math.min(m, t.execStart), TEL_WIN[0]);
const callWinStart = minTurnStart - 1000;
let CSV_ARGS;
if (IS_TODAY) {
  const hrs = Math.max(26, Math.ceil((nowMs - callWinStart) / 3600000) + 1);
  CSV_ARGS = ['--last', `${hrs}h`];
} else if (!DATE_ARG && RANGE === '7d') {
  if (callWinStart < TEL_WIN[0]) {
    const hrs = Math.max(169, Math.ceil((nowMs - callWinStart) / 3600000) + 1);
    CSV_ARGS = ['--last', `${hrs}h`]; ROW_WIN = TEL_WIN;
  } else CSV_ARGS = ['7d'];
} else {
  const ageMs = nowMs - Math.min(TEL_WIN[0], callWinStart);
  CSV_ARGS = ageMs <= 6.5 * 86400000 ? ['7d'] : ageMs <= 29.5 * 86400000 ? ['30d'] : ['all'];
}
let headerDone = false, col = null, pending = '', inQ = false;
function consumeRecord(f) {
  if (f.length === 1 && f[0] === '') return;
  const v = (k) => (col[k] >= 0 ? (f[col[k]] ?? '') : ''), t = Date.parse(v('time'));
  const rawSess = v('session').trim(), mapped = rawSess ? (provMap.get(rawSess) || (created.has(rawSess) ? rawSess : '')) : '';
  if (mapped && !Number.isNaN(t) && t >= callWinStart && t < TEL_WIN[1]) {
    const durMs = Math.max(0, Math.round(num(v('duration_ms')))), ttftMs = Math.max(0, Math.min(durMs, Math.round(num(v('ttft_ms')))));
    const s = Math.round(t);
    let arr = callsBySid.get(mapped); if (!arr) { arr = []; callsBySid.set(mapped, arr); }
    arr.push({ s, e: s + durMs, ttft: ttftMs });
  }
  if (ROW_WIN && (Number.isNaN(t) || t < ROW_WIN[0] || t >= ROW_WIN[1])) return;
  const status = v('status').trim(), err = String(v('error')).toLowerCase() === 'true', rej = String(v('rejected')).toLowerCase() === 'true', tries = num(v('tries'));
  const r = { t, cost: num(v('cost_usd')), provider: v('provider') || 'unknown', model: v('model') || 'unknown', effort: v('effort').trim(),
    input: num(v('input_tokens')), output: num(v('output_tokens')), cw: num(v('cache_write_tokens')), cr: num(v('cache_read_tokens')), reasoning: num(v('reasoning_tokens')),
    status, err, rej, tries, bad: err || rej || (status && status !== '200') || tries > 1, session: rawSess };
  rowCount++;
  if (!r.session) emptySession++; else if (!mapped) totals.unmapped++; else mappedRows++;
  const info = mapped ? resolve(mapped) : { bucket: 'adhoc_or_unknown', reason: r.session ? 'unmapped' : 'empty_session' };
  const b = bucketAgg[info.bucket], skey = mapped || (r.session ? `raw:${r.session}` : '(empty)');
  b.cost += r.cost; b.calls++; if (r.bad) { b.badCalls++; b.badCost += r.cost; } b.sessions.add(skey);
  const sa = bump(sessAgg, skey, r); sa.bucket = info.bucket; sa.reason = info.reason; sa.sid = mapped; sa.raw = r.session; sa.label = mapped ? (labels.get(mapped) || '') : '';
  const mk = `${r.model}|${r.effort || '-'}`;
  if (!sa.models) sa.models = new Map();
  sa.models.set(mk, (sa.models.get(mk) || 0) + r.cost);
  const activeDm = mapped ? dispatchAt(mapped, r.t) : null;
  const rowRole = classifyRole({ sid: mapped, label: sa.label, bucket: info.bucket }, activeDm);
  let ra = roleAgg.get(rowRole);
  if (!ra) { ra = { cost: 0, calls: 0, badCalls: 0, badCost: 0, input: 0, cr: 0, cw: 0, sessSet: new Set(), models: new Map() }; roleAgg.set(rowRole, ra); }
  ra.cost += r.cost; ra.calls++; if (r.bad) { ra.badCalls++; ra.badCost += r.cost; }
  ra.input += r.input; ra.cr += r.cr; ra.cw += r.cw; ra.sessSet.add(skey);
  ra.models.set(mk, (ra.models.get(mk) || 0) + r.cost);
  if (!sa.roleCost) sa.roleCost = new Map();
  sa.roleCost.set(rowRole, (sa.roleCost.get(rowRole) || 0) + r.cost);
  if (rowRole.startsWith('Worker:')) {
    const cBot = activeDm?.creatorSid ? resolveBot(activeDm.creatorSid) : '';
    const rowBot = mapped ? ((cBot && cBot !== 'other') ? cBot : resolveBot(mapped)) : 'other';
    let wm = workerMatrix.get(rowBot);
    if (!wm) { wm = { total: 0, sessSet: new Set(), byRole: Object.fromEntries(WORKER_ROLES.map((x) => [x, 0])) }; workerMatrix.set(rowBot, wm); }
    wm.total += r.cost; wm.sessSet.add(skey); wm.byRole[rowRole] = (wm.byRole[rowRole] || 0) + r.cost;
  }
  totals.cost += r.cost; totals.calls++; totals.input += r.input; totals.output += r.output; totals.cw += r.cw; totals.cr += r.cr; totals.reasoning += r.reasoning;
  if (r.bad) { totals.badCalls++; totals.badCost += r.cost; }
  if (r.err) totals.err++; if (r.rej) totals.rej++; if (r.status && r.status !== '200') { totals.non200++; badStatus.set(r.status, (badStatus.get(r.status) || 0) + 1); } if (r.tries > 1) totals.retry++;
  if (info.bucket === 'item_direct' && info.itemUid) bump(itemAgg, info.itemUid, r);
  bump(modelAgg, mk, r); bump(provAgg, r.provider, r);
}
function onLine(rawLine) {
  const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
  if (!headerDone) {
    const h = line.replace(/^\uFEFF/, ''); if (!h.trim()) return;
    const hdr = parseLine(h).map((s) => s.trim()), ix = Object.fromEntries(hdr.map((n, i) => [n, i]));
    const miss = KEY_COLS.filter((n) => (ix[n] ?? -1) < 0);
    if (miss.length) throw new Error(`magpie CSV missing key columns: ${miss.join(', ')}`);
    col = Object.fromEntries([...KEY_COLS.map((n) => [n, ix[n]]), ...OPT_COLS.map((n) => [n, ix[n] ?? -1])]); headerDone = true; return;
  }
  if (pending || inQ) { pending += '\n' + line; inQ = scanQuoteState(line, inQ); if (inQ) return; const rec = pending; pending = ''; consumeRecord(parseQuoted(rec)); return; }
  if (!line) return;
  if (!line.includes('"')) { consumeRecord(line.split(',')); return; }
  if (scanQuoteState(line, false)) { pending = line; inQ = true; return; }
  consumeRecord(parseQuoted(line));
}
try { await streamCsv(CSV_ARGS, onLine); } catch (e) { console.error(String(e.message || e)); process.exit(1); }
freezeConflicts = true;

const bucketSum = BUCKETS.reduce((s, b) => s + bucketAgg[b].cost, 0), delta = Math.abs(bucketSum - totals.cost);
if (delta > 1e-6) { console.error(`守恒校验失败: Top=${totals.cost} buckets=${bucketSum} delta=${delta}`); process.exit(1); }

const turnsBySid = new Map();
for (const t of rawTurns) { let arr = turnsBySid.get(t.sid); if (!arr) { arr = []; turnsBySid.set(t.sid, arr); } arr.push(t); }
const turnRows = [];
for (const [sid, sturns] of turnsBySid) {
  sturns.sort((a, b) => a.e - b.e || a.s - b.s);
  let prevEnd = -Infinity;
  for (const t of sturns) { t.ms0 = Math.min(t.e, Math.max(t.execStart, prevEnd)); t.calls = 0; t.asyncDispatches = 0; t.ttftIvs = []; t.llmIvs = []; prevEnd = Math.max(prevEnd, t.e); }
  const calls = (callsBySid.get(sid) || []).sort((a, b) => a.s - b.s);
  let ti = 0;
  for (const c of calls) {
    while (ti < sturns.length && sturns[ti].e <= c.s) ti++;
    if (ti >= sturns.length) break;
    const cEnd = c.s + 1000;
    let best = null, bestOv = 0;
    for (let k = ti; k < sturns.length && sturns[k].ms0 < cEnd; k++) {
      const tk = sturns[k], ov = c.e > c.s ? Math.min(c.e, tk.e) - Math.max(c.s, tk.ms0) : 0;
      if (ov > bestOv) { bestOv = ov; best = tk; }
    }
    if (!best) for (let k = ti; k < sturns.length && sturns[k].ms0 < cEnd; k++) { const tk = sturns[k]; if (c.s >= tk.ms0 && c.s < tk.e) { best = tk; break; } }
    if (!best) for (let k = ti; k < sturns.length && sturns[k].ms0 < cEnd; k++) { const tk = sturns[k]; if (c.s >= tk.ms0 - 999 && c.s < tk.e && c.e + 999 > tk.ms0) { best = tk; break; } }
    if (!best) continue;
    best.calls++;
    const ls = Math.max(best.ms0, c.s), le = Math.min(best.e, c.e), te = Math.min(best.e, c.s + c.ttft);
    if (le > ls) best.llmIvs.push([ls, le]);
    if (te > ls) best.ttftIvs.push([ls, te]);
  }
  const cDispatches = (dispatchesByCreator.get(sid) || []).slice().sort((a, b) => a - b);
  let di = 0;
  for (const ds of cDispatches) {
    while (di < sturns.length && sturns[di].e <= ds) di++;
    if (di >= sturns.length) break;
    let own = null;
    for (let k = di; k < sturns.length && sturns[k].ms0 <= ds + 1000; k++) { if (ds >= sturns[k].ms0 && ds < sturns[k].e) { own = sturns[k]; break; } }
    if (!own && ds >= sturns[di].ms0 - 1000 && ds < sturns[di].e) own = sturns[di];
    if (own) own.asyncDispatches++;
  }
  for (const t of sturns) {
    const e2e = t.e - t.s, ttft = mergeLen(t.ttftIvs), llm = mergeLen(t.llmIvs), gen = llm - ttft, toolOrGap = e2e - llm;
    if (ttft < 0 || gen < 0 || toolOrGap < 0 || ttft + gen + toolOrGap !== e2e) {
      console.error(`交互级时间守恒失败: sid=${t.sid} e2e=${e2e} parts=${ttft}/${gen}/${toolOrGap}`); process.exit(1);
    }
    turnRows.push({ sid: t.sid, bot: resolveBot(t.sid), isWorker: parents.has(t.sid), label: labels.get(t.sid) || '', state: t.state, calls: t.calls, asyncDispatches: t.asyncDispatches, e2e, ttft, gen, toolOrGap });
  }
}
function summarizeTurns(arr) {
  const e2es = arr.map((r) => r.e2e).sort((a, b) => a - b);
  let calls = 0, asyncDispatches = 0, e2e = 0, ttft = 0, gen = 0, toolOrGap = 0;
  for (const r of arr) { calls += r.calls; asyncDispatches += r.asyncDispatches; e2e += r.e2e; ttft += r.ttft; gen += r.gen; toolOrGap += r.toolOrGap; }
  return { turns: arr.length, calls, asyncDispatches, p50: qtile(e2es, 0.5), p90: qtile(e2es, 0.9), max: e2es.length ? e2es[e2es.length - 1] : 0, e2e, ttft, gen, toolOrGap };
}
const turnSummary = summarizeTurns(turnRows);
const turnDelta = Math.abs((turnSummary.ttft + turnSummary.gen + turnSummary.toolOrGap) - turnSummary.e2e);
if (turnDelta !== 0) { console.error(`交互级总时间守恒失败: delta=${turnDelta}ms`); process.exit(1); }
const turnBotMap = new Map();
for (const r of turnRows) { let arr = turnBotMap.get(r.bot); if (!arr) { arr = []; turnBotMap.set(r.bot, arr); } arr.push(r); }
const turnByBot = [...turnBotMap.entries()].map(([bot, arr]) => ({ bot, ...summarizeTurns(arr) })).sort((a, b) => b.e2e - a.e2e);
const topSlowTurns = [...turnRows].sort((a, b) => b.e2e - a.e2e).slice(0, 10);
const topSlowCoordTurns = turnRows.filter((r) => !r.isWorker).sort((a, b) => b.e2e - a.e2e).slice(0, 5);

const inWinEv = (ts) => (winCap < TEL_WIN[1] ? ts <= winCap : ts < winCap);
const isLiveWin = winCap >= nowMs;
const itemRows = [];
for (const it of winItems) {
  const startTs = it.createdAt;
  if (!Number.isFinite(startTs) || startTs <= 0 || startTs >= winCap) continue;
  const evs = [];
  for (const ev of itemEventsByUid.get(it.uid) || []) {
    if (ev.created_at == null) continue;
    const ts = Math.round(Number(ev.created_at));
    if (!Number.isFinite(ts) || ts <= 0) continue;
    if (!inWinEv(ts)) break;
    let d = {}; try { d = JSON.parse(ev.data) || {}; } catch (e) { noteErr('item_events json', e); }
    evs.push({ ts, kind: ev.kind, d });
  }
  let initSt = 'planned';
  if (!evs.length) initSt = isLiveWin ? (it.status || 'planned') : 'planned';
  else if (evs[0].kind === 'status') initSt = evs[0].d.from || (isLiveWin ? (it.status || 'planned') : 'planned');
  let snapSt = initSt, lastCloseTs = null;
  for (const ev of evs) {
    const next = ev.kind === 'made' ? (ev.d.status || 'planned') : (ev.kind === 'status' && ev.d.to ? ev.d.to : snapSt);
    if ((next === 'done' || next === 'canceled') && snapSt !== next) lastCloseTs = ev.ts;
    snapSt = next;
  }
  const rawClosed = it.closedAt != null ? Math.round(Number(it.closedAt)) : NaN;
  if (lastCloseTs == null && !evs.some((e) => e.kind === 'status') && Number.isFinite(rawClosed) && rawClosed > 0 && inWinEv(rawClosed) && (it.status === 'done' || it.status === 'canceled')) {
    snapSt = it.status; lastCloseTs = rawClosed;
  }
  const isClosed = snapSt === 'done' || snapSt === 'canceled';
  if (isClosed && (lastCloseTs == null || lastCloseTs < TEL_WIN[0])) continue;
  const closedInWin = isClosed, endTs = closedInWin ? Math.max(startTs, lastCloseTs) : winCap, e2e = endTs - startTs;
  let curSt = initSt, curTs = startTs;
  const acc = { active: 0, waiting: 0, needs_you: 0, other_gap: 0 };
  const addDur = (st, dt) => { if (dt <= 0) return; if (st === 'working') acc.active += dt; else if (st === 'waiting') acc.waiting += dt; else if (st === 'needs_you') acc.needs_you += dt; else acc.other_gap += dt; };
  for (const ev of evs) {
    if (ev.ts > endTs) break;
    const ts = Math.max(curTs, Math.min(endTs, ev.ts));
    if (ts > curTs) addDur(curSt, ts - curTs);
    if (ev.kind === 'made') curSt = ev.d.status || 'planned'; else if (ev.kind === 'status' && ev.d.to) curSt = ev.d.to;
    curTs = ts;
  }
  if (endTs > curTs) addDur(curSt, endTs - curTs);
  if (acc.active + acc.waiting + acc.needs_you + acc.other_gap !== e2e) {
    console.error(`任务级时间守恒失败: item=#${it.number} e2e=${e2e} acc=${JSON.stringify(acc)}`); process.exit(1);
  }
  itemRows.push({ uid: it.uid, number: it.number, bot: botById.get(it.ownerBotId) || 'other', title: it.title, status: snapSt, closedInWin, e2e, ...acc });
}
function summarizeItems(arr) {
  const e2es = arr.map((r) => r.e2e).sort((a, b) => a - b);
  let e2e = 0, active = 0, waiting = 0, needs_you = 0, other_gap = 0;
  for (const r of arr) { e2e += r.e2e; active += r.active; waiting += r.waiting; needs_you += r.needs_you; other_gap += r.other_gap; }
  return { count: arr.length, p50: qtile(e2es, 0.5), p90: qtile(e2es, 0.9), max: e2es.length ? e2es[e2es.length - 1] : 0, e2e, active, waiting, needs_you, other_gap };
}
const closedRows = itemRows.filter((r) => r.closedInWin), openRows = itemRows.filter((r) => !r.closedInWin);
const itemSummary = summarizeItems(itemRows), closedItemSummary = summarizeItems(closedRows), openItemSummary = summarizeItems(openRows);
const itemDelta = Math.abs((itemSummary.active + itemSummary.waiting + itemSummary.needs_you + itemSummary.other_gap) - itemSummary.e2e);
if (itemDelta !== 0) { console.error(`任务级总时间守恒失败: delta=${itemDelta}ms`); process.exit(1); }
const topClosedItems = [...closedRows].sort((a, b) => b.e2e - a.e2e).slice(0, 10);
const topOpenItems = [...openRows].sort((a, b) => b.e2e - a.e2e).slice(0, 5);

const tel = [];
if (fs.existsSync(TEL)) {
  try { for (const line of fs.readFileSync(TEL, 'utf8').split('\n')) { if (!line.trim()) continue; try { const j = JSON.parse(line), t = Date.parse(j.ts); if (!Number.isNaN(t) && t >= TEL_WIN[0] && t < TEL_WIN[1]) tel.push(j); } catch (e) { /* skip malformed telemetry line */ } } }
  catch (e) { noteErr('telemetry read', e); }
}

// Finalize per-dispatch role / workerMatrix aggregates & build sessRows
for (const ra of roleAgg.values()) { ra.sessions = ra.sessSet.size; delete ra.sessSet; }
for (const wm of workerMatrix.values()) { wm.sessions = wm.sessSet.size; delete wm.sessSet; }
const sessRows = [...sessAgg.entries()].map(([key, a]) => {
  const domRole = [...(a.roleCost || new Map()).entries()].sort((x, y) => y[1] - x[1])[0]?.[0] || classifyRole(a);
  const bot = a.sid ? resolveBot(a.sid) : 'other';
  if (a.sid) roleBySid.set(a.sid, domRole);
  return { key, role: domRole, bot, ...a };
});
const roleSum = [...roleAgg.values()].reduce((acc, a) => acc + a.cost, 0), roleDelta = Math.abs(roleSum - totals.cost);
if (roleDelta > 1e-6) { console.error(`角色成本守恒失败: Top=${totals.cost} roles=${roleSum} delta=${roleDelta}`); process.exit(1); }
const workerTotalCost = WORKER_ROLES.reduce((s, r) => s + (roleAgg.get(r)?.cost || 0), 0);
const workerMatSum = [...workerMatrix.values()].reduce((s, r) => s + r.total, 0);
if (Math.abs(workerMatSum - workerTotalCost) > 1e-6) { console.error(`Worker派单方矩阵守恒失败: ${workerMatSum} vs ${workerTotalCost}`); process.exit(1); }
const roleRows = [...roleAgg.entries()].sort((a, b) => b[1].cost - a[1].cost);
const workerMatRows = [...workerMatrix.entries()].sort((a, b) => b[1].total - a[1].total);
const shortModel = (m) => { const s = m.replace(/^.*\//, ''); return MODEL_ALIASES[s] || s; };
const topModelsText = (mMap, totalC, n = 2) => [...(mMap || new Map()).entries()].sort((a, b) => b[1] - a[1]).slice(0, n)
  .map(([k, c]) => { const [m, e] = k.split('|'); return `${shortModel(m)}${e && e !== '-' ? ':' + e : ''}(${totalC ? ((c / totalC) * 100).toFixed(0) : 0}%)`; }).join(', ') || '-';
const highCostSess = [...sessRows].sort((a, b) => b.cost - a.cost).slice(0, 6);

// Tool & Bash subcommand wall-clock + Action anatomy + Anti-decay closed-loop scanner (streaming)
function classifyBash(raw) {
  let s = String(raw || '').trim();
  if (!s) return 'other';
  for (let i = 0; i < 14; i++) {
    const prev = s;
    s = s.replace(/^\s*(?:#[^\n]*(?:\n|$)|\n)+/, '');
    s = s.replace(/^(?:set\s+-[^\n;&|]+|export\s+[^\n;&|]+|unset\s+[^\n;&|]+|shopt\s+[^\n;&|]+)(?:\s*(?:&&|;|\n)\s*|$)/, '');
    s = s.replace(/^(?:cd|mkdir|rm|echo|printf|touch|true|:|pwd|date)\b[^\n;&|]*(?:\s*(?:&&|;|\n)\s*)/, '');
    s = s.replace(/^(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S*)(?:[ \t]+|\n))+)/, '');
    s = s.replace(/^(?:env\s+(?:-\S+\s+)*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*|timeout\s+(?:-\S+\s+)*\S+\s+|(?:\/usr\/bin\/)?time\s+(?:-(?:f|o)\s+\S+\s+|-\S+\s+)*|nice\s+(?:-\S+\s+)*|nohup\s+)/, '');
    if (s === prev) break;
  }
  const firstLine = (s.split(/\n/)[0] || '').trim();
  if (!firstLine) return 'other';
  const seg = firstLine.split(/\s*(?:&&|\|\||;|\|)\s*/)[0].trim();
  const toks = seg.match(/(?:"[^"]*"|'[^']*'|\S)+/g) || [];
  if (!toks.length) return 'other';
  let bin = toks[0].replace(/^["']|["']$/g, '');
  if (bin.includes('ORCA_CLI_COMMAND') || /\/orca$/.test(bin)) bin = 'orca';
  else if (bin.includes('/')) bin = path.basename(bin);
  bin = bin.replace(/\.com$|\.exe$/i, '').toLowerCase();
  const rest = toks.slice(1).map((t) => t.replace(/^["']|["']$/g, ''));
  if (bin === 'sleep' || bin === 'nvidia-smi' || bin === 'cnmon') return 'sleep/GPU轮询';
  if (bin === 'python3' || bin === 'python') {
    if (/\bpytest\b|\bunittest\b/.test(seg) || rest.some((t) => /(?:^|\/)test_[^/]*\.py$/.test(t))) return 'python3 (tests)';
    const py = rest.find((t) => /\.py$/i.test(t));
    if (py && !rest.includes('-c')) return `python3 ${path.basename(py)}`;
    if (rest.includes('-c') || rest.includes('-') || /<<-?\s*['"]?[A-Za-z0-9_]+/.test(s)) return 'python3 -c/heredoc (inline)';
    return 'python3 (other)';
  }
  if (bin === 'pytest') return 'python3 (tests)';
  if (bin === 'node') {
    const js = rest.find((t) => /\.(?:m|c)?js$/i.test(t));
    if (js && !rest.includes('-e') && !rest.includes('--eval')) return `node ${path.basename(js)}`;
    if (rest.includes('-e') || rest.includes('--eval') || /<<-?\s*['"]?[A-Za-z0-9_]+/.test(s)) return 'node -e/heredoc (inline)';
    return 'node (other)';
  }
  if (bin === 'git') {
    let sub = '';
    for (let i = 0; i < rest.length; i++) {
      const t = rest[i];
      if (t === '-C' || t === '-c' || t === '--git-dir' || t === '--work-tree') { i++; continue; }
      if (!t.startsWith('-') && /^[a-z0-9_-]+$/i.test(t)) { sub = t.toLowerCase(); break; }
    }
    return sub ? `git ${sub}` : 'git';
  }
  if (bin === 'orca' || bin === 'gh' || bin.endsWith('cli')) {
    const sub = rest.find((t) => !t.startsWith('-') && /^[a-z0-9_-]+$/i.test(t));
    return sub ? `${bin} ${sub.toLowerCase()}` : bin;
  }
  if (/^[a-z0-9._-]+$/.test(bin)) return bin;
  return 'other';
}
function classifyOp(tool, input) {
  if (tool === 'Read') {
    const fp = String(input?.file_path || '');
    if (/review-pack|findings-|verdict\.json|static-card|diff\.patch/i.test(fp)) return 'Read:审查包';
    if (/\.(?:md|txt|json|jsonl|log|ya?ml)$/i.test(fp)) return 'Read:文档/日志';
    return 'Read:源码';
  }
  if (tool === 'Bash') return classifyBash(input?.command);
  if (tool === 'Skill') return `Skill:${String(input?.skill || 'unknown').slice(0, 22)}`;
  return tool;
}
function firstTimestampMs(fp) {
  let fd;
  try {
    fd = fs.openSync(fp, 'r');
    const buf = Buffer.allocUnsafe(8192);
    const n = fs.readSync(fd, buf, 0, 8192, 0);
    const m = buf.toString('utf8', 0, n).match(/"timestamp"\s*:\s*"([^"]+)"/);
    return m ? Date.parse(m[1]) : NaN;
  } catch (e) { return NaN; }
  finally { if (fd !== undefined) { try { fs.closeSync(fd); } catch (e) { /* ignore */ } } }
}
const TS_RE = /"timestamp"\s*:\s*"([^"]+)"/;
const TOOL_RES_RE = /"tool_use_id"\s*:\s*"([^"]+)"/g;
const PRE_READ_ERR = 'PreToolUse:Read hook error: [pre_read_guard]';
const POLL_CMD_RE = /(?:^|[;&|(\n]\s*|\b(?:do|then)\s+)(?:(?:\/usr\/bin\/|\/bin\/)?(?:sleep|nvidia-smi|cnmon))(?=\s|$)/;
const BENCH_SKILL_RE = /serving|perf|helper|benchmark|nsys|jump|remote[-_]?session|experiment|sandbox|cli[-_]?test|gpu|cluster/i;
function stripShellQuotes(cmd, qvals = null) {
  const s = String(cmd || '');
  let out = '', i = 0;
  const heredocs = [];
  const pushQ = (val, dyn) => {
    if (!qvals) return '_';
    qvals.push({ val, dyn });
    return `__Q${qvals.length - 1}__`;
  };
  while (i < s.length) {
    const c = s[i];
    if (c === '\\' && i + 1 < s.length) { out += c + s[i + 1]; i += 2; continue; }
    if (c === "'") {
      const ansi = i > 0 && s[i - 1] === '$';
      if (ansi) out = out.slice(0, -1);
      i++;
      let buf = '';
      while (i < s.length) {
        if (ansi && s[i] === '\\' && i + 1 < s.length) { buf += s[i + 1]; i += 2; continue; }
        if (s[i] === "'") { i++; break; }
        buf += s[i++];
      }
      out += pushQ(buf, false);
      continue;
    }
    if (c === '"') {
      i++;
      let buf = '', dyn = false;
      while (i < s.length) {
        if (s[i] === '\\' && i + 1 < s.length) { buf += s[i + 1]; i += 2; continue; }
        if (s[i] === '"') { i++; break; }
        if (s[i] === '$' || s[i] === '`') dyn = true;
        buf += s[i++];
      }
      out += pushQ(buf, dyn);
      continue;
    }
    if (c === '<' && s[i + 1] === '<' && s[i + 2] !== '<') {
      const m = s.slice(i).match(/^<<(-?)[ \t]*(?:['"]([A-Za-z_][A-Za-z0-9_]*)['"]|\\?([A-Za-z_][A-Za-z0-9_]*))/);
      if (m) {
        heredocs.push({ delim: m[2] || m[3], stripTabs: m[1] === '-' });
        out += ' ';
        i += m[0].length;
        continue;
      }
    }
    if (c === '\n') {
      out += '\n';
      i++;
      while (heredocs.length && i < s.length) {
        const hd = heredocs.shift();
        while (i < s.length) {
          const nl = s.indexOf('\n', i);
          const end = nl >= 0 ? nl : s.length;
          const line = s.slice(i, end);
          i = nl >= 0 ? nl + 1 : s.length;
          const norm = hd.stripTabs ? line.replace(/^\t+/, '') : line;
          if (norm === hd.delim) break;
        }
      }
      continue;
    }
    out += c;
    i++;
  }
  return out;
}
const GIT_GLOBAL_ARG_OPTS = new Set(['-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env']);
const GIT_DIFF_META_OPTS = new Set(['--stat', '--numstat', '--shortstat', '--name-only', '--name-status', '--summary', '--dirstat', '--raw', '--check', '--quiet']);
const GIT_DIFF_PATCH_OPTS = new Set(['-p', '--patch', '-u']);
function hasFullGitDiff(unq, qvals = null) {
  const segs = String(unq || '').replace(/\$\(/g, ';').split(/[;&|\n`]+/);
  for (const seg of segs) {
    const rawToks = seg.trim().split(/\s+/).filter(Boolean).map((t) => t.replace(/^\(+|\)+$/g, '')).filter(Boolean);
    let idx = 0;
    while (idx < rawToks.length && (/^(?:if|then|do|else|elif|!|env|command|time)$/.test(rawToks[idx]) || /^[A-Za-z_][A-Za-z0-9_]*=/.test(rawToks[idx]))) idx++;
    if (idx >= rawToks.length || !/^(?:\/usr\/bin\/)?git$/.test(rawToks[idx])) continue;
    idx++;
    while (idx < rawToks.length && rawToks[idx].startsWith('-')) {
      const opt = rawToks[idx++];
      if (GIT_GLOBAL_ARG_OPTS.has(opt) && idx < rawToks.length) idx++;
    }
    if (rawToks[idx] !== 'diff') continue;
    const args = [];
    for (let j = idx + 1; j < rawToks.length; j++) {
      if (/^(?:[0-9]*[<>]|&>)/.test(rawToks[j])) break;
      args.push(rawToks[j]);
    }
    const hasMeta = args.some((a) => GIT_DIFF_META_OPTS.has(a) || /^--(?:stat|dirstat)=/.test(a));
    const hasPatch = args.some((a) => GIT_DIFF_PATCH_OPTS.has(a));
    if (hasMeta && !hasPatch) continue;
    const dd = args.indexOf('--');
    if (dd >= 0) {
      const paths = args.slice(dd + 1);
      if (paths.length === 1) {
        let dyn = /\$/.test(paths[0]);
        const p = qvals ? paths[0].replace(/__Q(\d+)__/g, (_, k) => {
          const q = qvals[Number(k)];
          if (!q || q.dyn) dyn = true;
          return q ? q.val : '_';
        }) : paths[0];
        const isBroad = dyn || !p || p === '_' || p.includes('\n') || /^(?:\.|\.\.|\.?\/|:\/?|\*)$/.test(p) || /[*?[\]]/.test(p) || p.endsWith('/') || p.startsWith(':(');
        if (!isBroad) continue;
      }
    }
    return true;
  }
  return false;
}

const READ_CAT_KEYS = ['firstRead', 'pagination', 'postEditRecheck', 'preReadGuardReslice', 'preReadGuardBlocked', 'preReadGuardDupBlocked', 'exactSame', 'postCompactDup', 'fullCoveredSubrange', 'overlapOther', 'otherRead', 'errorOrNoResult'];
const EDIT_TOOL_NAMES = new Set(['Edit', 'Write', 'MultiEdit', 'NotebookEdit']);
const normSliceVal = (v) => v == null ? null : typeof v === 'boolean' ? Number(v) : typeof v === 'number' ? (Number.isInteger(v) ? v : String(v)) : String(v);
const zeroCats = () => Object.fromEntries(READ_CAT_KEYS.map((k) => [k, 0]));
function classifyReadStats(readEvents, readResults, editEvents, editResults) {
  const categories = zeroCats(), byRole = {}, sessions = new Map();
  const add = (ev, ts, order, kind) => {
    let a = sessions.get(ev.sessKey);
    if (!a) sessions.set(ev.sessKey, a = []);
    a.push({ ts, order, kind, ev });
  };
  for (const ev of readEvents) add(ev, ev.ts, ev.seq * 2, 'read');
  for (const ed of editEvents) { const r = editResults.get(ed.id); if (r && r.success === true) add(ed, Number.isFinite(r.ts) ? r.ts : ed.ts, ed.seq * 2 + 1, 'edit'); }
  const bump = (role, cat) => {
    categories[cat]++;
    const rk = role || '未绑定/外部会话', r = byRole[rk] || (byRole[rk] = { total: 0, categories: zeroCats() });
    r.total++; r.categories[cat]++;
  };
  for (const items of sessions.values()) {
    items.sort((a, b) => (a.ts - b.ts) || (a.order - b.order));
    const paths = new Map();
    const stateFor = (p) => { let s = paths.get(p); if (!s) paths.set(p, s = { seen: false, edited: false, blockedGen: null, ranges: [] }); return s; };
    for (const it of items) {
      const ev = it.ev;
      if (it.kind === 'edit') { if (ev.path) { const s = stateFor(ev.path); if (s.seen) s.edited = true; } continue; }
      if (!ev.path) { bump(ev.role, 'errorOrNoResult'); continue; }
      const res = readResults.get(ev.id), s = stateFor(ev.path);
      if (!res || res.isError === true) {
        if (res && res.preGuard === 'slice') { bump(ev.role, 'preReadGuardBlocked'); s.blockedGen = ev.gen; }
        else if (res && res.preGuard === 'dup') bump(ev.role, 'preReadGuardDupBlocked');
        else bump(ev.role, 'errorOrNoResult');
        continue;
      }
      if (ev.pages != null) { bump(ev.role, 'otherRead'); s.seen = true; continue; }
      const fm = res.fileMeta, off = ev.rawOffset, lim = ev.rawLimit, sliced = off != null || lim != null;
      let start = 1, end, full = false;
      if (fm) {
        start = Number.isFinite(fm.startLine) && fm.startLine >= 1 ? Math.floor(fm.startLine) : 1;
        end = start + (Number.isFinite(fm.numLines) ? Math.max(0, Math.floor(fm.numLines)) : 0);
        full = fm.full === true;
      } else {
        start = Number.isInteger(off) && off > 1 ? off : 1;
        end = start + (Number.isInteger(lim) && lim >= 0 ? lim : (sliced ? 2000 : 1e9));
      }
      if (end <= start) end = start + 1;
      const key = JSON.stringify([ev.path, normSliceVal(off), normSliceVal(lim)]);
      const overlaps = s.ranges.filter((r) => Math.max(r.off, start) < Math.min(r.end, end));
      const same = overlaps.filter((r) => r.gen === ev.gen);
      let cat;
      if (s.edited && s.seen) { cat = 'postEditRecheck'; s.edited = false; s.ranges = []; s.blockedGen = null; }
      else if (s.blockedGen === ev.gen && sliced) { cat = 'preReadGuardReslice'; s.blockedGen = null; }
      else if (!s.seen) cat = 'firstRead';
      else if (same.some((r) => r.key === key)) cat = 'exactSame';
      else if (sliced && same.some((r) => r.full && r.off <= start && r.end >= end)) cat = 'fullCoveredSubrange';
      else if (same.length) cat = 'overlapOther';
      else if (overlaps.some((r) => r.gen < ev.gen)) cat = 'postCompactDup';
      else if (sliced) cat = 'pagination';
      else cat = 'otherRead';
      bump(ev.role, cat);
      s.seen = true;
      s.ranges.push({ off: start, end, gen: ev.gen, full, key });
    }
  }
  const totalReads = READ_CAT_KEYS.reduce((n, k) => n + categories[k], 0), bad = categories.postCompactDup + categories.exactSame;
  return {
    totalReads, categories,
    normalBehavior: { pagination: categories.pagination, postEditRecheck: categories.postEditRecheck, preReadGuardSlicing: categories.preReadGuardReslice + categories.preReadGuardBlocked },
    badReread: { postCompactDup: categories.postCompactDup, exactSame: categories.exactSame, total: bad, rate: totalReads ? bad / totalReads : 0 },
    byRole,
  };
}

async function scanToolTiming() {
  const toolAgg = new Map(), bashAgg = new Map(), actionAgg = new Map();
  let filesScanned = 0, filesSkippedFuture = 0, totalCalls = 0, totalMs = 0, skippedLong = 0;
  let globalReads = 0, globalRepeatReads = 0, globalExtraReads = 0, globalMultiFiles = 0;
  const readEvents = [], editEvents = [], readResults = new Map(), editResults = new Map();
  const seenReadUseIds = new Set();
  let readSeq = 0;
  const reviewSidsSeen = new Set(), reviewSidsGitDiff = new Set();
  const benchSidsSeen = new Set(), benchSidsSkill = new Set(), benchSidsPoll = new Set();
  let benchPollCalls = 0, benchPollAfterSkill = 0;
  const getAct = (role) => {
    let a = actionAgg.get(role);
    if (!a) { a = { ops: new Map(), opTotal: 0, reads: 0, repeatReads: 0, extraReads: 0, preReadHits: 0 }; actionAgg.set(role, a); }
    return a;
  };
  if (!PROJECTS_DIR || !fs.existsSync(PROJECTS_DIR)) {
    const rs = classifyReadStats([], new Map(), [], new Map());
    rs.globalReads = 0; rs.reconcilesToGlobalReads = true;
    return { filesScanned, filesSkippedFuture, totalCalls, totalMs, skippedLong, tools: [], bashTop: [], actionAgg,
      antiDecay: { globalReads, globalRepeatReads, globalExtraReads, globalMultiFiles, readStats: rs, reviewSidsSeen, reviewSidsGitDiff, benchSidsSeen, benchSidsSkill, benchSidsPoll, benchPollCalls, benchPollAfterSkill } };
  }
  const addStat = (m, k, dt) => { let a = m.get(k); if (!a) { a = { calls: 0, ms: 0, dts: [] }; m.set(k, a); } a.calls++; a.ms += dt; a.dts.push(dt); };
  let projDirs = [];
  try { projDirs = fs.readdirSync(PROJECTS_DIR, { withFileTypes: true }).filter((d) => d.isDirectory()).map((d) => path.join(PROJECTS_DIR, d.name)); }
  catch (e) { noteErr('projects dir read', e); projDirs = []; }
  const checkFuture = TEL_WIN[1] < nowMs;
  for (const dir of projDirs) {
    let entries = [];
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { noteErr(`readdir ${path.basename(dir)}`, e); continue; }
    for (const ent of entries) {
      if (!ent.isFile() || !ent.name.endsWith('.jsonl')) continue;
      const fp = path.join(dir, ent.name);
      let st; try { st = fs.statSync(fp); } catch (e) { noteErr('stat transcript', e); continue; }
      if (st.mtimeMs < TEL_WIN[0] - 60000) continue;
      if (checkFuture) {
        const ft = firstTimestampMs(fp);
        if (!Number.isNaN(ft) && ft >= TEL_WIN[1]) { filesSkippedFuture++; continue; }
      }
      filesScanned++;
      const base = ent.name.slice(0, -6);
      const orcaSid = provMap.get(base) || (created.has(base) ? base : '');
      const sessInfo = orcaSid ? { sid: orcaSid, label: labels.get(orcaSid) || '', bucket: resolve(orcaSid).bucket } : null;
      const tl = orcaSid ? dispatchTimeline.get(orcaSid) : null;
      const hasMultiDisp = Boolean(tl && tl.length > 1);
      const fixedRole = orcaSid
        ? ((tl && tl.length === 1) ? classifyRole(sessInfo, tl[0]) : (roleBySid.get(orcaSid) || classifyRole(sessInfo)))
        : '未绑定/外部会话';
      const roleAtTs = (ts) => (hasMultiDisp ? classifyRole(sessInfo, dispatchAt(orcaSid, ts)) : fixedRole);
      const isRev = (r) => r === 'Worker:A3初审' || r === 'Worker:A4终审' || r === 'Worker:R2+复审';
      const isBench = (r) => r === 'Worker:实机压测/环境/盲测';
      const pending = new Map(), sessReads = new Map(), roleReads = new Map();
      const recordResult = (id, ts, inWin, isPreReadErr) => {
        if (inWin && isPreReadErr) getAct(roleAtTs(ts)).preReadHits++;
        const p = pending.get(id);
        if (!p) return;
        pending.delete(id);
        if (!inWin) return;
        const dt = ts - p.ts;
        if (dt < 0) return;
        if (dt > 1800000) { skippedLong++; return; }
        totalCalls++; totalMs += dt;
        addStat(toolAgg, p.tool, dt);
        if (p.tool === 'Bash') addStat(bashAgg, p.bashKey || 'other', dt);
      };
      let sawRevWin = false, sawBenchWin = false, sawBenchSkill = false;
      let fileGen = 0;
      try {
        const stream = fs.createReadStream(fp, { encoding: 'utf8', highWaterMark: 256 * 1024 });
        const rl = readline.createInterface({ input: stream, crlfDelay: Infinity });
        for await (const line of rl) {
          if (line.length < 40 || !line.includes('"timestamp"') || line.includes('"type":"api-request-blob"')) continue;
          const hasUse = line.includes('"tool_use"'), hasRes = line.includes('"tool_result"');
          if (!hasUse && !hasRes) {
            if (line.includes('"compact_boundary"')) {
              try { const c = JSON.parse(line); if (c?.type === 'system' && c.subtype === 'compact_boundary') fileGen++; } catch (e) {}
            }
            continue;
          }
          let obj; try { obj = JSON.parse(line); } catch (e) { continue; }
          if (obj && obj.type === 'system' && obj.subtype === 'compact_boundary') fileGen++;
          const ts = Date.parse(obj.timestamp || '');
          if (Number.isNaN(ts)) continue;
          const content = obj.message?.content;
          if (!Array.isArray(content)) continue;
          const inWin = ts >= TEL_WIN[0] && ts < TEL_WIN[1];
          for (const b of content) {
            if (!b || typeof b !== 'object') continue;
            if (b.type === 'tool_use' && b.id && b.name) {
              const tool = String(b.name), bashKey = tool === 'Bash' ? classifyBash(b.input?.command) : '';
              if (tool === 'Read' && b.id) {
                if (seenReadUseIds.has(b.id)) continue; // global replay dedupe by real tool_use id
                seenReadUseIds.add(b.id);
              }
              pending.set(b.id, { tool, bashKey, ts });
              if (inWin) {
                const curRole = roleAtTs(ts), curAct = getAct(curRole);
                const isRevRole = isRev(curRole), isBenchRole = isBench(curRole);
                if (isRevRole) sawRevWin = true;
                if (isBenchRole) sawBenchWin = true;
                const op = classifyOp(tool, b.input);
                curAct.opTotal++; curAct.ops.set(op, (curAct.ops.get(op) || 0) + 1);
                if (tool === 'Read') {
                  const rfp = String(b.input?.file_path || '');
                  if (rfp) {
                    sessReads.set(rfp, (sessReads.get(rfp) || 0) + 1);
                    let rm = roleReads.get(curRole); if (!rm) { rm = new Map(); roleReads.set(curRole, rm); }
                    rm.set(rfp, (rm.get(rfp) || 0) + 1);
                  }
                  curAct.reads++; globalReads++;
                  readEvents.push({ id: b.id, ts, seq: readSeq++, sessKey: fp, path: rfp, rawOffset: b.input?.offset ?? null, rawLimit: b.input?.limit ?? null, pages: b.input?.pages ?? null, gen: fileGen, role: curRole });
                } else if (tool === 'Bash') {
                  const qvals = [];
                  const unq = stripShellQuotes(b.input?.command, qvals);
                  if (isRevRole && hasFullGitDiff(unq, qvals)) reviewSidsGitDiff.add(orcaSid || base);
                  if (isBenchRole && POLL_CMD_RE.test(unq)) {
                    benchPollCalls++; benchSidsPoll.add(orcaSid || base);
                    if (sawBenchSkill) benchPollAfterSkill++;
                  }
                } else if (tool === 'Skill' && isBenchRole) {
                  if (BENCH_SKILL_RE.test(String(b.input?.skill || ''))) { sawBenchSkill = true; benchSidsSkill.add(orcaSid || base); }
                }
                if (EDIT_TOOL_NAMES.has(tool)) {
                  const ep = String(b.input?.file_path || b.input?.path || '');
                  if (ep) editEvents.push({ id: b.id, ts, seq: readSeq++, sessKey: fp, path: ep });
                }
              }
            } else if (b.type === 'tool_result' && b.tool_use_id) {
              const p = pending.get(b.tool_use_id);
              const pTool = p?.tool;
              const isErr = b.is_error === true;
              const errText = typeof b.content === 'string' ? b.content : Array.isArray(b.content) ? b.content.map((x) => (typeof x?.text === 'string' ? x.text : '')).join('\n') : '';
              const isHookErr = inWin && isErr && (!pTool || pTool === 'Read') && errText.includes(PRE_READ_ERR);
              const isDupErr = isHookErr && errText.includes('拦截同会话重复读取');
              const isSliceErr = isHookErr && (errText.includes('拦截大切片读取') || errText.includes('拦截无切片整读'));
              const isPreErr = isDupErr || isSliceErr;
              if (pTool === 'Read') {
                const tf = obj.toolUseResult?.file, sl = Number(tf?.startLine), nl = Number(tf?.numLines), tl = Number(tf?.totalLines);
                const fileMeta = tf && typeof tf === 'object' && Number.isFinite(sl) && Number.isFinite(nl) && Number.isFinite(tl) ? { startLine: sl, numLines: nl, totalLines: tl, full: sl === 1 && nl === tl } : null;
                readResults.set(b.tool_use_id, { isError: isErr, preGuard: isDupErr ? 'dup' : isSliceErr ? 'slice' : false, fileMeta });
              } else if (pTool && EDIT_TOOL_NAMES.has(pTool)) {
                editResults.set(b.tool_use_id, { success: !isErr, ts });
              }
              recordResult(b.tool_use_id, ts, inWin, isPreErr);
            }
          }
        }
      } catch (e) { noteErr(`transcript ${ent.name}`, e); }
      if (sawRevWin) reviewSidsSeen.add(orcaSid || base);
      if (sawBenchWin) benchSidsSeen.add(orcaSid || base);
      for (const cnt of sessReads.values()) {
        if (cnt >= 2) { globalMultiFiles++; globalRepeatReads += cnt; globalExtraReads += cnt - 1; }
      }
      for (const [rName, fMap] of roleReads) {
        const rAct = getAct(rName);
        for (const cnt of fMap.values()) {
          if (cnt >= 2) { rAct.repeatReads += cnt; rAct.extraReads += cnt - 1; }
        }
      }
    }
  }
  const readStats = classifyReadStats(readEvents, readResults, editEvents, editResults);
  readStats.globalReads = globalReads;
  readStats.reconcilesToGlobalReads = readStats.totalReads === globalReads;
  const fin = (m) => [...m.entries()].map(([name, a]) => {
    a.dts.sort((x, y) => x - y);
    return { name, calls: a.calls, ms: a.ms, p50: qtile(a.dts, 0.5), p90: qtile(a.dts, 0.9), max: a.dts[a.dts.length - 1] || 0 };
  }).sort((a, b) => b.ms - a.ms);
  return {
    filesScanned, filesSkippedFuture, totalCalls, totalMs, skippedLong, tools: fin(toolAgg), bashTop: fin(bashAgg), actionAgg,
    antiDecay: { globalReads, globalRepeatReads, globalExtraReads, globalMultiFiles, readStats, reviewSidsSeen, reviewSidsGitDiff, benchSidsSeen, benchSidsSkill, benchSidsPoll, benchPollCalls, benchPollAfterSkill },
  };
}
const toolTiming = await scanToolTiming();

// Script effectiveness audit (latest block in TEL_WIN from cron-effectiveness.log)
function parseCronEffectiveness() {
  const out = { present: fs.existsSync(CRON_EFF), snapshotTs: null, overall: null, items: [], misses: [], latestAnyTs: null };
  if (!out.present) return out;
  let lines = [];
  try { lines = fs.readFileSync(CRON_EFF, 'utf8').split('\n'); } catch (e) { noteErr('cron-eff read', e); return out; }
  const blocks = [];
  let cur = null;
  for (const line of lines) {
    const hm = line.match(/^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+\[cron-effectiveness-audit\]\s+(.*)$/);
    if (hm) {
      const ts = Date.parse(hm[1].replace(' ', 'T'));
      const ov = (hm[2].match(/overall=(\S+)/) || [])[1] || '';
      cur = { tsStr: hm[1], ts, overall: ov, items: [] };
      blocks.push(cur);
      continue;
    }
    if (!cur) continue;
    const im = line.match(/^\s+-\s+([^:]+):\s+state=(\S+)\s+status=(\S+)\s+recall=(\S+)\s+miss=(\d+)\s+run_ok=(\S+)\s+metric=(.*)$/);
    if (im) cur.items.push({ name: im[1].trim(), state: im[2], status: im[3], recall: im[4], miss: Number(im[5]), runOk: im[6], metric: im[7].trim() });
  }
  if (blocks.length) out.latestAnyTs = blocks[blocks.length - 1].tsStr;
  const inWin = blocks.filter((b) => !Number.isNaN(b.ts) && b.ts >= TEL_WIN[0] && b.ts < TEL_WIN[1]);
  const chosen = inWin.length ? inWin[inWin.length - 1] : null;
  if (chosen) {
    out.snapshotTs = chosen.tsStr; out.overall = chosen.overall; out.items = chosen.items;
    out.misses = chosen.items.filter((x) => x.status !== 'PASS' || x.miss > 0);
  }
  return out;
}
const cronEff = parseCronEffectiveness();

// Review entry shadow ledger (prep_v2_shadow.jsonl, excluding only tempfile unit-test dirs; shadow_error tracked separately)
const UNIT_TMP_RE = /^\/(?:var\/)?tmp\/tmp[a-z0-9_]+(?:\/|$)/i;
function parsePrepShadow() {
  const rank = { L0: 0, L1: 1, L2: 2, L3: 3 };
  const out = { present: fs.existsSync(SHADOW), totalInWin: 0, filteredTmp: 0, shadowErrors: 0, realCount: 0, scopePassed: 0, scopeMissed: [], downgraded: 0, unchanged: 0, upgraded: 0, aGateRejected: 0, shadowOnlyRejected: 0, estDelta: 0, transitions: {} };
  if (!out.present) return out;
  let lines = [];
  try { lines = fs.readFileSync(SHADOW, 'utf8').split('\n'); } catch (e) { noteErr('prep shadow read', e); return out; }
  for (const line of lines) {
    if (!line.trim()) continue;
    let j; try { j = JSON.parse(line); } catch (e) { continue; }
    const ts = Date.parse(j.ts || '');
    if (Number.isNaN(ts) || ts < TEL_WIN[0] || ts >= TEL_WIN[1]) continue;
    out.totalInWin++;
    const repo = String(j.repo || '');
    if (!repo || UNIT_TMP_RE.test(repo)) { out.filteredTmp++; continue; }
    if (Boolean(j.shadow_error)) { out.shadowErrors++; continue; }
    out.realCount++;
    if (j.caller_passed_scope === true) out.scopePassed++;
    else out.scopeMissed.push({ ts: fmtLocalTs(ts), repo, aLevel: j.a_level || '-', bLevel: j.b_level || '-' });
    const aL = j.a_level, bL = j.b_level;
    const aRej = String(j.a_gate || '').startsWith('REJECT'), bRej = !bL || String(j.b_gate || '').startsWith('REJECT');
    if (aRej) out.aGateRejected++;
    else if (bRej) out.shadowOnlyRejected++;
    else if (aL in rank && bL in rank) {
      const tk = `${aL}->${bL}`;
      out.transitions[tk] = (out.transitions[tk] || 0) + 1;
      if (rank[bL] < rank[aL]) out.downgraded++;
      else if (rank[bL] > rank[aL]) out.upgraded++;
      else out.unchanged++;
    }
    const ed = Number(j.est_delta);
    if (Number.isFinite(ed)) out.estDelta += ed;
  }
  return out;
}
const prepShadow = parsePrepShadow();

// Closed-loop anti-decay indicators (Review pack size / Native review_launch A1 pre-prep / Broadcast repeat-pin)
function computeAntiDecayExtra() {
  // Native review_launch A1 pre-prep hit rate (from pack manifest.json["a1_prep"] + a1-brief.md) & review-pack sizes
  const packsSeen = new Map();
  let launchesTotal = 0, a1Eligible = 0, launchesWithA1 = 0, a1Skipped = 0, a1Fallback = 0, a1Unknown = 0, launchesWithStaticCard = 0;
  const byPack = new Map();
  for (const [did, ent] of revDispAll) {
    const ts = Date.parse(ent.ts || '');
    if (Number.isNaN(ts) || ts < TEL_WIN[0] || ts >= TEL_WIN[1]) continue;
    const pd = String(ent.pack_dir || '');
    if (!pd) continue;
    let rec = byPack.get(pd);
    if (!rec) { rec = { level: '', minRound: Infinity }; byPack.set(pd, rec); }
    const lv = String(ent.level || '').toUpperCase();
    if (/^L[1-3]$/.test(lv) && (!rec.level || lv > rec.level)) rec.level = lv;
    const rd = Number(ent.round);
    if (Number.isFinite(rd) && rd >= 1 && rd < rec.minRound) rec.minRound = rd;
  }
  for (const [pd, rec] of byPack) {
    launchesTotal++;
    let hasCard = false, manifest = null, hasBrief = false;
    if (fs.existsSync(pd)) {
      try {
        const files = fs.readdirSync(pd);
        if (fs.existsSync(path.join(pd, 'static-card', 'fact-card.md'))) hasCard = true;
        if (fs.existsSync(path.join(pd, 'a1-brief.md'))) hasBrief = true;
        const mp = path.join(pd, 'manifest.json');
        if (fs.existsSync(mp)) {
          try { manifest = JSON.parse(fs.readFileSync(mp, 'utf8')); } catch (e) { /* ignore */ }
        }
        for (const f of files) {
          if (!/^review-pack.*\.md$/i.test(f)) continue;
          const rp = path.join(pd, f);
          try { const st = fs.statSync(rp); if (st.isFile()) packsSeen.set(rp, st.size); } catch (e) { /* ignore */ }
        }
      } catch (e) { /* ignore */ }
    }
    if (rec.minRound === 1) {
      if (!manifest || typeof manifest !== 'object') {
        a1Unknown++;
      } else {
        const a1Status = String(manifest.a1_prep || '').toLowerCase();
        const cf = Array.isArray(manifest.changed_files) ? manifest.changed_files : [];
        const changedLines = cf.reduce((s, r) => s + num(r?.added) + num(r?.deleted), 0);
        const bundleBytes = num(manifest.bundle_bytes);
        const meetsThresh = changedLines >= 500 || cf.length >= 8 || bundleBytes > 65536;
        const canRun = manifest.gate === 'PASS' && manifest.effective_level !== 'no_code_diff';
        if (a1Status === 'ok' || a1Status === 'shadow') { a1Eligible++; launchesWithA1++; }
        else if (a1Status === 'fallback') { a1Eligible++; a1Fallback++; }
        else if (!canRun || !meetsThresh) { a1Skipped++; }
        else if (hasBrief) { a1Eligible++; launchesWithA1++; }
        else if (manifest.bundle_bytes == null) { a1Unknown++; }
        else { a1Eligible++; }
      }
    }
    if (hasCard) launchesWithStaticCard++;
  }
  try {
    for (const name of fs.readdirSync('/tmp')) {
      const p = path.join('/tmp', name);
      if (UNIT_TMP_RE.test(p)) continue;
      let st; try { st = fs.statSync(p); } catch (e) { continue; }
      if (st.isDirectory()) {
        try {
          for (const f of fs.readdirSync(p)) {
            if (!/^review-pack.*\.md$/i.test(f)) continue;
            const rp = path.join(p, f);
            try {
              const rst = fs.statSync(rp);
              if (rst.isFile() && rst.mtimeMs >= TEL_WIN[0] && rst.mtimeMs < TEL_WIN[1]) packsSeen.set(rp, rst.size);
            } catch (e) { /* ignore */ }
          }
        } catch (e) { /* ignore */ }
      } else if (st.isFile() && /review[-_]?pack.*\.md$/i.test(name) && st.mtimeMs >= TEL_WIN[0] && st.mtimeMs < TEL_WIN[1]) {
        packsSeen.set(p, st.size);
      }
    }
  } catch (e) { /* ignore /tmp read errors */ }
  const packSizes = [...packsSeen.entries()].map(([p, bytes]) => ({ path: p, bytes })).sort((a, b) => b.bytes - a.bytes);
  const oversizedPacks = packSizes.filter((x) => x.bytes > 65536);

  // Broadcast consecutive repeat-pin detector (formal scheduled broadcasts only, owner-action block only)
  const formalBroadcasts = broadcastMsgs.filter((bm) => !parents.has(bm.sid) && !dispatchMeta.has(bm.sid) && (/^\d{1,2}:\d{2}\s*全队事务播报/.test(bm.name) || automation.has(bm.sid)));
  const NON_PIN_SEC_RE = /(?:\d{1,2}:\d{2}\s*)?(?:全队事务|全队)?总览|健康度诊断|健康巡检|项目健康度|各\s*Bot|今日进展|已合入|在途事项/;
  const NON_PIN_HEAD_RE = new RegExp(`^(?:[-*>\\s]*\\*{0,2})(?:${NON_PIN_SEC_RE.source})`);
  const extractPins = (text) => {
    const lines = String(text || '').split('\n');
    const pins = new Map();
    let inPinBlock = false;
    for (const rawLine of lines) {
      const tr = rawLine.trim();
      if (!tr) continue;
      const isHeading = /^#{1,3}\s+/.test(tr);
      const isNonPinBoundary = /^(?:---+|\*{3,})/.test(tr) || isHeading || NON_PIN_HEAD_RE.test(tr);
      const isPinCue = /需要你|待你|拍板|动手|Needs you|置顶/i.test(tr) && !NON_PIN_SEC_RE.test(tr);
      if (isNonPinBoundary && !(!inPinBlock && isHeading && isPinCue)) {
        if (inPinBlock) break;
        continue;
      }
      if (!inPinBlock) {
        if (!isPinCue) continue;
        inPinBlock = true;
        if (isHeading) continue;
      }
      if (/^[#>*-]*\s*\*{0,2}[^\n]*[：:]\*{0,2}$/.test(tr)) continue;
      if (NON_PIN_SEC_RE.test(tr)) continue;
      const mrs = tr.match(/!\d{2,6}/g) || [];
      const colonIdx = tr.search(/[:：]/);
      const beforeColon = colonIdx >= 0 ? tr.slice(0, colonIdx) : '';
      const afterColon = colonIdx >= 0 ? tr.slice(colonIdx + 1).trim().replace(/^\*{1,2}\s*/, '') : '';
      const isZeroSummary = (colonIdx >= 0 && !/!\d{2,6}/.test(beforeColon) && /^(?:0\s*[项单笔个条件]|(?:暂|当前)?无(?:\s*$|[\s*（(，,。；;]|(?:阻塞|待你|需你|待拍板|待办|待处理|新项|需要你)))/i.test(afterColon))
        || /(?:卡片|mr|当前)\s*\*{0,2}\s*0\s*[项单笔个条件]|无待你|无需你/i.test(tr)
        || (!mrs.length && /0\s*[项单笔个条件](?:阻塞|待)/.test(tr));
      if (isZeroSummary) continue;
      const shas = new Set((tr.match(/\b[0-9a-f]{7,40}\b/g) || []).filter((x) => /[a-f]/.test(x)).map((x) => x.toLowerCase()));
      const evts = new Set([...tr.matchAll(/(?<!暂无|无|没有|未|尚无|并无)(?:已合入|新获|刚发出|刚已|新增|已解除|已审批)/g)].map((m) => m[0]));
      const sig = tr.replace(/[*`>\s]+/g, '');
      if (mrs.length) {
        for (const mr of mrs) pins.set(mr, { shas, evts, sig, sample: tr.slice(0, 80) });
      } else if (/^[-*\d.]/.test(tr)) {
        const norm = tr.replace(/[*`>\-\d:：()（）\s]+/g, '').slice(0, 24);
        if (norm.length >= 6) pins.set(norm, { shas, evts, sig, sample: tr.slice(0, 80) });
      }
    }
    return pins;
  };
  const repeatPins = [];
  let prevPins = null, prevName = '';
  for (const bm of formalBroadcasts) {
    const curPins = extractPins(bm.text);
    if (prevPins) {
      for (const [k, info] of curPins) {
        const pInfo = prevPins.get(k);
        if (!pInfo) continue;
        const newSha = [...info.shas].some((sh) => !pInfo.shas.has(sh));
        const newEvt = [...info.evts].some((ev) => !pInfo.evts.has(ev));
        if (!newSha && !(newEvt && info.sig !== pInfo.sig)) repeatPins.push({ key: k, from: prevName, to: bm.name, sample: info.sample });
      }
    }
    prevPins = curPins; prevName = bm.name;
  }
  return { launchesTotal, a1Eligible, launchesWithA1, a1Skipped, a1Fallback, a1Unknown, launchesWithStaticCard, packCount: packSizes.length, maxPackBytes: packSizes[0]?.bytes || 0, oversizedPacks, broadcastsScanned: formalBroadcasts.length, repeatPins };
}
const antiExtra = computeAntiDecayExtra();

for (const e of dbErrors) console.error(`[db] ${e}`);
const comp = new Map();
for (const e of tel) {
  const c = String(e.component || e.hook || e.source || 'unknown'); let s = comp.get(c); if (!s) { s = { triggers: 0, active: 0, bytes: 0, fail: 0, actions: {} }; comp.set(c, s); }
  s.triggers++; const a = String(e.action || ''); s.actions[a] = (s.actions[a] || 0) + 1; if (!['pass', 'noop'].includes(a)) s.active++;
  const bs = Number(e.bytes_saved ?? e.saved_bytes ?? 0); if (Number.isFinite(bs) && bs > 0) s.bytes += bs; if (Number(e.exit) !== 0) s.fail++;
}
const telFails = tel.filter((e) => Number(e.exit) !== 0);
const usd = (n) => `$${n.toFixed(4)}`, pct = (n, d) => `${d ? ((n / d) * 100).toFixed(1) : '0.0'}%`;
const hit = (a) => { const d = a.input + a.cr + a.cw; return d ? a.cr / d : 0; };
const cut = (s, n) => { s = String(s || '').replace(/\s+/g, ' '); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
const cell = (s, n) => cut(s, n).replace(/\|/g, '｜');
const provLabel = (p) => String(PROVIDER_LABELS[p] ?? p), sortCost = (m) => [...m.entries()].sort((a, b) => b[1].cost - a[1].cost);
const models = sortCost(modelAgg), providers = sortCost(provAgg);
const topItemsOut = sortCost(itemAgg).slice(0, 10).map(([uid, a]) => { const m = itemMeta.get(uid) || { number: '?', title: uid }; return { uid, number: m.number, title: m.title, ...a }; });
const autoTop = sessRows.filter((s) => s.bucket === 'automation_ops').sort((a, b) => b.cost - a.cost).slice(0, 8), coordTop = sessRows.filter((s) => s.bucket === 'coordinator_shared').sort((a, b) => b.cost - a.cost).slice(0, 6), unknownTop = sessRows.filter((s) => s.bucket === 'adhoc_or_unknown').sort((a, b) => b.cost - a.cost).slice(0, 5);
const lowModels = models.filter(([, a]) => a.calls >= 20).sort((a, b) => hit(a[1]) - hit(b[1])).slice(0, 5), lowSess = sessRows.filter((s) => s.calls >= 20).sort((a, b) => hit(a) - hit(b)).slice(0, 5);
const sessLabel = (s) => s.sid ? `${s.sid.slice(0, 8)}${s.label ? ' ' + cut(s.label, 34) : ''}` : s.raw ? `unmapped:${s.raw.slice(0, 8)}` : '(empty session)';
const hookComps = [...comp.keys()].filter((k) => !k.startsWith('cron_')), cronComps = [...comp.keys()].filter((k) => k.startsWith('cron_'));
const actionsText = (s) => Object.entries(s.actions).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}=${v}`).join(', ') || '-';
const winLabel = DATE_ARG ? `date ${DATE_ARG}（本地 00:00~24:00）` : RANGE === 'today' ? `today（本地 ${ymd(now)} 00:00 起）` : RANGE === 'yesterday' ? `yesterday（本地 ${ymd(new Date(dayStart(-1)))} 00:00~24:00）` : '7d（近 7 日）';
const L = [];
L.push(`# 每日 Top-Down 运维报告 · ${RANGE}`, '', `- 生成时间：${now.toLocaleString('sv-SE', { hour12: false })} · 区间：${winLabel}`,
  `- Top 总账（Total USD 唯一主轴）：${usd(totals.cost)} · calls=${totals.calls} · tokens=${totals.input + totals.output + totals.cw + totals.cr}（in=${totals.input} out=${totals.output} cache_w=${totals.cw} cache_r=${totals.cr}）· 缓存命中率=${(hit(totals) * 100).toFixed(2)}%`,
  `- 守恒校验: Top=${usd(totals.cost)} | 4桶合计=${usd(bucketSum)} (Δ=$${delta.toFixed(6)}) | 角色合计=${usd(roleSum)} (Δ=$${roleDelta.toFixed(6)})`,
  `- 耗时守恒: 交互级 ${turnSummary.turns} 轮 E2E=${dur(turnSummary.e2e)} Δ=${turnDelta}ms | 任务级 ${itemSummary.count} 条 E2E=${dur(itemSummary.e2e)} Δ=${itemDelta}ms`, '');
L.push('## 1. 每分钱花在哪（Total USD 主轴）', '', '### 1.1 四桶总账', '', '| 桶 | 费用 | 占比 | 调用 | 失败/重试率 | 会话数 |', '|---|---:|---:|---:|---:|---:|');
for (const b of BUCKETS) { const a = bucketAgg[b]; L.push(`| ${b} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.calls} | ${pct(a.badCalls, a.calls)} | ${a.sessions.size} |`); }
L.push(`| **合计** | **${usd(bucketSum)}** | 100.0% | ${totals.calls} | ${pct(totals.badCalls, totals.calls)} | - |`);
L.push('', '### 1.2 按功能/角色拆解（与 Total USD 严格守恒）', '', '| 功能/角色 | 费用 | 占比 | 会话数 | 调用 | 缓存命中率 | 主模型分布 |', '|---|---:|---:|---:|---:|---:|---|');
for (const [role, a] of roleRows) {
  L.push(`| ${role} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.sessions} | ${a.calls} | ${(hit(a) * 100).toFixed(1)}% | ${cell(topModelsText(a.models, a.cost, 2), 44)} |`);
}
L.push(`| **合计** | **${usd(roleSum)}** | 100.0% | ${sessRows.length} | ${totals.calls} | ${(hit(totals) * 100).toFixed(1)}% | - |`);
if (workerMatRows.length) {
  L.push('', 'Worker 分派单方 × 角色成本矩阵（经 `orchestration.db` 归属真实派单 Bot，与 Worker 合计严格守恒）：', '',
    '| 派单 Bot | Worker合计 | 占Total | 会话 | A1调研 | A2编码 | A2返工 | 实机压测/盲测 | A3初审 | A4终审 | R2+复审 |',
    '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|');
  const colSums = Object.fromEntries(WORKER_ROLES.map((r) => [r, 0]));
  let totalWSess = 0;
  for (const [bot, row] of workerMatRows) {
    totalWSess += row.sessions;
    for (const r of WORKER_ROLES) colSums[r] += row.byRole[r] || 0;
    L.push(`| ${cell(bot, 14)} | ${usd(row.total)} | ${pct(row.total, totals.cost)} | ${row.sessions} | ${WORKER_ROLES.map((r) => `$${(row.byRole[r] || 0).toFixed(2)}`).join(' | ')} |`);
  }
  L.push(`| **Worker合计** | **${usd(workerTotalCost)}** | ${pct(workerTotalCost, totals.cost)} | ${totalWSess} | ${WORKER_ROLES.map((r) => `$${colSums[r].toFixed(2)}`).join(' | ')} |`);
}
L.push('', '### 1.3 各子阶段 / Action 内部逐操作解剖表', '',
  '| Action/角色 | 会话数 | 总USD | 均USD/场 | 均API轮 | bad reread率(postCompactDup+exactSame) | pre_read_guard | 内部 Top 6 操作占比 |',
  '|---|---:|---:|---:|---:|---:|---:|---|');
const readByRole = toolTiming.antiDecay.readStats?.byRole || {};
const actionAnatomy = roleRows.map(([role, a]) => {
  const act = toolTiming.actionAgg.get(role) || { ops: new Map(), opTotal: 0, reads: 0, repeatReads: 0, extraReads: 0, preReadHits: 0 };
  const topOps = [...act.ops.entries()].sort((x, y) => y[1] - x[1]).slice(0, 6);
  const topOpsText = topOps.map(([k, v]) => `${k}(${act.opTotal ? ((v / act.opTotal) * 100).toFixed(0) : 0}%)`).join(', ') || '-';
  const avgUsd = a.sessions ? a.cost / a.sessions : 0;
  const avgCalls = a.sessions ? a.calls / a.sessions : 0;
  const rr = readByRole[role];
  const roleReads = rr ? rr.total : act.reads;
  const roleBad = rr ? ((rr.categories.postCompactDup || 0) + (rr.categories.exactSame || 0)) : 0;
  const repeatPct = roleReads ? (roleBad / roleReads) * 100 : 0;
  L.push(`| ${role} | ${a.sessions} | ${usd(a.cost)} | $${avgUsd.toFixed(2)} | ${avgCalls.toFixed(1)} | ${roleReads ? `${repeatPct.toFixed(1)}% (${roleBad}/${roleReads})` : '-'} | ${act.preReadHits} | ${cell(topOpsText, 92)} |`);
  return { role, sessions: a.sessions, cost: a.cost, avgUsd, avgApiCalls: avgCalls, reads: roleReads, legacyReads: act.reads, repeatReads: roleBad, legacyRepeatReads: act.repeatReads, extraReads: act.extraReads, repeatReadRate: roleReads ? roleBad / roleReads : 0, badRereadReads: roleBad, readCategories: rr?.categories || null, preReadGuardHits: act.preReadHits, opTotal: act.opTotal, topOps: topOps.map(([op, count]) => ({ op, count, pct: act.opTotal ? count / act.opTotal : 0 })) };
});
L.push('', '单类/单会话高耗共性：');
if (roleRows.length) {
  const top2 = roleRows.slice(0, 2);
  const top2Cost = top2.reduce((acc, [, a]) => acc + a.cost, 0);
  L.push(`- 角色集中度：Top-2 角色（${top2.map(([r, a]) => `${r} ${pct(a.cost, totals.cost)}`).join(' + ')}）合计 ${usd(top2Cost)}（占 Total USD ${pct(top2Cost, totals.cost)}）`);
}
const over10 = sessRows.filter((s) => s.cost >= 10), longSess = highCostSess.filter((s) => s.calls >= 100), lowHitHigh = highCostSess.filter((s) => hit(s) < 0.88);
L.push(`- 高耗单会话共性：单会话 >=$10 共 ${over10.length} 个（合计 ${usd(over10.reduce((x, s) => x + s.cost, 0))}，占 ${pct(over10.reduce((x, s) => x + s.cost, 0), totals.cost)}）；Top-6 中长会话(calls>=100) ${longSess.length} 个、低缓存(hit<88%) ${lowHitHigh.length} 个`);
for (const s of highCostSess) {
  L.push(`  - ${sessLabel(s)} [${s.role} · ${s.bot}]：${usd(s.cost)}（${pct(s.cost, totals.cost)}）· ${s.calls} calls · hit=${(hit(s) * 100).toFixed(1)}% · ${topModelsText(s.models, s.cost, 1)}`);
}
L.push('', `- Provider 分布（参考）：${providers.map(([p, a]) => `${provLabel(p)} ${usd(a.cost)} (${pct(a.cost, totals.cost)}, hit=${(hit(a) * 100).toFixed(1)}%)`).join(' · ') || '无'}`);
L.push('', '模型×档位 Top 10：', '', '| 模型 | effort | 费用 | 占比 | 调用 | 缓存命中率 |', '|---|---|---:|---:|---:|---:|');
for (const [k, a] of models.slice(0, 10)) { const [m, e] = k.split('|'); L.push(`| ${cell(m, 36)} | ${e} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.calls} | ${(hit(a) * 100).toFixed(1)}% |`); }
L.push('', 'Top-10 最贵 Item（item_direct）：', '', '| Item | 标题 | 费用 | 调用 | 失败/重试率 |', '|---|---|---:|---:|---:|');
for (const it of topItemsOut) L.push(`| #${it.number} | ${cell(it.title, 48)} | ${usd(it.cost)} | ${it.calls} | ${pct(it.badCalls, it.calls)} |`);
L.push('', '## 2. 怎么省', '');
L.push(`- 缓存命中率低谷模型×档位（calls>=20）：${lowModels.length ? '' : '无'}`);
for (const [k, a] of lowModels) { const [m, e] = k.split('|'); L.push(`  - ${m} [${e}]: hit=${(hit(a) * 100).toFixed(1)}% · calls=${a.calls} · cost=${usd(a.cost)}`); }
L.push(`- 缓存命中率低谷会话（calls>=20）：${lowSess.length ? '' : '无'}`);
for (const s of lowSess) L.push(`  - ${sessLabel(s)}: hit=${(hit(s) * 100).toFixed(1)}% · calls=${s.calls} · cost=${usd(s.cost)} · ${s.role}`);
L.push(`- 失败/重试浪费：${usd(totals.badCost)}（${totals.badCalls} 次，占 calls ${pct(totals.badCalls, totals.calls)}）；error=true ${totals.err} · rejected=true ${totals.rej} · status!=200 ${totals.non200} · tries>1 ${totals.retry}`);
const autoAgg = bucketAgg.automation_ops, coordAgg = bucketAgg.coordinator_shared;
L.push(`- automation_ops Top 运维税：${usd(autoAgg.cost)}（占比 ${pct(autoAgg.cost, totals.cost)}，${autoAgg.calls} calls / ${autoAgg.sessions.size} sessions）`);
for (const s of autoTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.role} · ${s.reason}）`);
L.push(`- coordinator_shared 总控台占比：${usd(coordAgg.cost)}（占比 ${pct(coordAgg.cost, totals.cost)}，${coordAgg.calls} calls / ${coordAgg.sessions.size} sessions）`);
for (const s of coordTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.role} · ${s.reason}）`);
L.push('', '## 3. 怎么提效', '');
L.push(`### 3.1 交互级（对话 Turn E2E 与守恒 Breakdown）`, '',
  `- 全队：${turnSummary.turns} 轮 · calls=${turnSummary.calls} · P50=${dur(turnSummary.p50)} · P90=${dur(turnSummary.p90)} · Max=${dur(turnSummary.max)} · 总计=${dur(turnSummary.e2e)}（TTFT ${dur(turnSummary.ttft)}/${pct(turnSummary.ttft, turnSummary.e2e)} + 生成 ${dur(turnSummary.gen)}/${pct(turnSummary.gen, turnSummary.e2e)} + 工具/空窗 ${dur(turnSummary.toolOrGap)}/${pct(turnSummary.toolOrGap, turnSummary.e2e)} · Δ=${turnDelta}ms；异步派发子Worker ${turnSummary.asyncDispatches} 次，非阻塞不从本地工具耗时扣除）`);
if (turnByBot.length) {
  L.push('', '分 Bot 耗时分布：', '', '| Bot | 轮次 | P50 | P90 | Max | E2E总计 | TTFT | 生成 | 工具/空窗 | 均calls |', '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|');
  for (const b of turnByBot) L.push(`| ${cell(b.bot, 16)} | ${b.turns} | ${dur(b.p50)} | ${dur(b.p90)} | ${dur(b.max)} | ${dur(b.e2e)} | ${pct(b.ttft, b.e2e)} | ${pct(b.gen, b.e2e)} | ${pct(b.toolOrGap, b.e2e)} | ${(b.calls / b.turns).toFixed(1)} |`);
}
if (topSlowTurns.length) {
  L.push('', 'Top-10 最慢对话轮次（全队，含 calls 暴露高频串行热点）：', '', '| 会话 | Bot | 角色 | calls | E2E | TTFT | 生成 | 工具/空窗 |', '|---|---|---|---:|---:|---:|---:|---:|');
  for (const r of topSlowTurns) L.push(`| ${cell(sessLabel(r), 40)} | ${cell(r.bot, 12)} | ${r.isWorker ? 'worker' : 'bot'} | ${r.calls} | ${dur(r.e2e)} | ${dur(r.ttft)} | ${dur(r.gen)} | ${dur(r.toolOrGap)} |`);
}
if (topSlowCoordTurns.length) {
  L.push('', 'Top-5 最慢协调 Bot 对话轮次（非 Worker，聚焦可脚本化热点）：', '', '| 会话 | Bot | calls | 派发 | E2E | TTFT | 生成 | 工具/空窗 |', '|---|---|---:|---:|---:|---:|---:|---:|');
  for (const r of topSlowCoordTurns) L.push(`| ${cell(sessLabel(r), 44)} | ${cell(r.bot, 12)} | ${r.calls} | ${r.asyncDispatches} | ${dur(r.e2e)} | ${dur(r.ttft)} | ${dur(r.gen)} | ${dur(r.toolOrGap)} |`);
}
L.push('', '### 3.2 任务级（Item 交付 E2E 与守恒 Breakdown）', '',
  `- 全量（共 ${itemSummary.count} 条，Δ=${itemDelta}ms）：窗口完结 ${closedItemSummary.count} 条（P50=${dur(closedItemSummary.p50)} · P90=${dur(closedItemSummary.p90)} · Max=${dur(closedItemSummary.max)}）| 在途 ${openItemSummary.count} 条（P50=${dur(openItemSummary.p50)} · P90=${dur(openItemSummary.p90)} · Max=${dur(openItemSummary.max)}）`,
  `- 状态时长守恒：总计=${dur(itemSummary.e2e)} = active ${dur(itemSummary.active)}（${pct(itemSummary.active, itemSummary.e2e)}）+ waiting ${dur(itemSummary.waiting)}（${pct(itemSummary.waiting, itemSummary.e2e)}）+ needs_you ${dur(itemSummary.needs_you)}（${pct(itemSummary.needs_you, itemSummary.e2e)}）+ other_gap ${dur(itemSummary.other_gap)}（${pct(itemSummary.other_gap, itemSummary.e2e)}）`);
if (topClosedItems.length) {
  L.push('', 'Top-10 最慢完结 Item（窗口内）：', '', '| Item | Bot | 状态 | E2E | active | waiting | needs_you | other_gap | 标题 |', '|---|---|---|---:|---:|---:|---:|---:|---|');
  for (const it of topClosedItems) L.push(`| #${it.number} | ${cell(it.bot, 12)} | ${it.status} | ${dur(it.e2e)} | ${dur(it.active)} | ${dur(it.waiting)} | ${dur(it.needs_you)} | ${dur(it.other_gap)} | ${cell(it.title, 38)} |`);
}
if (topOpenItems.length) {
  L.push('', 'Top-5 最久在途 Item：', '', '| Item | Bot | 状态 | E2E | active | waiting | needs_you | other_gap | 标题 |', '|---|---|---|---:|---:|---:|---:|---:|---|');
  for (const it of topOpenItems) L.push(`| #${it.number} | ${cell(it.bot, 12)} | ${it.status} | ${dur(it.e2e)} | ${dur(it.active)} | ${dur(it.waiting)} | ${dur(it.needs_you)} | ${dur(it.other_gap)} | ${cell(it.title, 38)} |`);
}
L.push('', '### 3.3 工具与 Bash 子命令墙钟耗时 Top', '',
  `- 扫描转录：${toolTiming.filesScanned} 个文件${toolTiming.filesSkippedFuture ? `（跳过窗口后新会话 ${toolTiming.filesSkippedFuture} 个）` : ''} · 命中 ${toolTiming.totalCalls} 次工具调用 · 总墙钟 ${dur(toolTiming.totalMs)}${toolTiming.skippedLong ? `（另排除 >30m 异常暂停 ${toolTiming.skippedLong} 次）` : ''}`);
if (toolTiming.tools.length) {
  L.push('', 'Tool 墙钟耗时 Top 10：', '', '| Tool | 调用次数 | 总墙钟 | 占比 | P50 | P90 | Max |', '|---|---:|---:|---:|---:|---:|---:|');
  for (const t of toolTiming.tools.slice(0, 10)) L.push(`| ${cell(t.name, 28)} | ${t.calls} | ${dur(t.ms)} | ${pct(t.ms, toolTiming.totalMs)} | ${dur(t.p50)} | ${dur(t.p90)} | ${dur(t.max)} |`);
}
const bashTotalMs = toolTiming.bashTop.reduce((x, b) => x + b.ms, 0);
if (toolTiming.bashTop.length) {
  L.push('', 'Bash 子命令墙钟耗时 Top 15：', '', '| Bash 子命令 | 调用次数 | 总墙钟 | 占 Bash% | P50 | P90 | Max |', '|---|---:|---:|---:|---:|---:|---:|');
  for (const b of toolTiming.bashTop.slice(0, 15)) L.push(`| ${cell(b.name, 34)} | ${b.calls} | ${dur(b.ms)} | ${pct(b.ms, bashTotalMs)} | ${dur(b.p50)} | ${dur(b.p90)} | ${dur(b.max)} |`);
}
L.push('', '### 3.4 脚本 / Hook / 审查入口命中率全盘账', '', `#### 3.4.1 Hook & Cron Telemetry（\`${TEL}\` · 命中 ${tel.length} 条${fs.existsSync(TEL) ? '' : '，文件不存在'}）`, '');
if (!comp.size) L.push('（无 telemetry 记录）');
else {
  L.push('Hook 打点：', '', '| Hook | 触发 | 拦截/截断/注入 | 命中率 | bytes_saved | 失败(exit!=0) | action 分布 |', '|---|---:|---:|---:|---:|---:|---|');
  for (const c of hookComps) { const s = comp.get(c); L.push(`| ${c} | ${s.triggers} | ${s.active} | ${pct(s.active, s.triggers)} | ${s.bytes.toLocaleString('en-US')} | ${s.fail} | ${actionsText(s)} |`); }
  L.push('', 'Cron 执行统计：', '', '| Cron | 执行次数 | 失败(exit!=0) | action 分布 | bytes_saved |', '|---|---:|---:|---|---:|');
  for (const c of cronComps) { const s = comp.get(c); L.push(`| ${c} | ${s.triggers} | ${s.fail} | ${actionsText(s)} | ${s.bytes.toLocaleString('en-US')} |`); }
}
L.push('', `#### 3.4.2 定时脚本有效性审计（\`${CRON_EFF}\`）`, '');
if (!cronEff.present) L.push('（cron-effectiveness.log 不存在）');
else if (!cronEff.snapshotTs) L.push(`（窗口内无审计快照；最新快照时间：${cronEff.latestAnyTs || '无'}）`);
else {
  L.push(`- 窗口内最新快照：\`${cronEff.snapshotTs}\` · overall=${cronEff.overall} · 共 ${cronEff.items.length} 项 · 未命中/告警 ${cronEff.misses.length} 项`, '');
  L.push('| 脚本/组件 | 状态 | recall | miss | run_ok | 指标与未命中明细 |', '|---|---|---:|---:|---:|---|');
  for (const x of cronEff.items) L.push(`| ${cell(x.name, 28)} | ${x.status} | ${x.recall} | ${x.miss} | ${x.runOk} | ${cell(x.metric, 72)} |`);
  if (cronEff.misses.length) {
    L.push('', '未命中/告警项：');
    for (const x of cronEff.misses) L.push(`- **${x.name}** (${x.status}, recall=${x.recall}, miss=${x.miss}): ${x.metric}`);
  } else L.push('', '- 未命中项：无（全部 PASS / miss=0）');
}
L.push('', `#### 3.4.3 审查入口定档与 Shadow 降档账（\`${SHADOW}\`）`, '');
if (!prepShadow.present) L.push('（prep_v2_shadow.jsonl 不存在）');
else {
  const transStr = Object.entries(prepShadow.transitions).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}×${v}`).join(', ') || '无';
  L.push(`- 窗口总记录 ${prepShadow.totalInWin} 条：过滤单测脏行 ${prepShadow.filteredTmp} 条${prepShadow.shadowErrors ? ` · Shadow 异常 ${prepShadow.shadowErrors} 条` : ''} → **真实项目仓 ${prepShadow.realCount} 条**`,
    `- \`caller_passed_scope\` 命中率：**${prepShadow.scopePassed}/${prepShadow.realCount}（${pct(prepShadow.scopePassed, prepShadow.realCount)}）**`,
    `- Shadow 降档效果：降档 ${prepShadow.downgraded} · 不变 ${prepShadow.unchanged} · 升档 ${prepShadow.upgraded} · 线上A门禁拦截 ${prepShadow.aGateRejected} · Shadow B增量拦截 ${prepShadow.shadowOnlyRejected} · 预估净成本变化 ${prepShadow.estDelta >= 0 ? '+' : '-'}$${Math.abs(prepShadow.estDelta).toFixed(4)}（迁移：${transStr}）`);
  if (prepShadow.scopeMissed.length) {
    L.push('- 未传 `--scope` 漏项（真实仓）：');
    for (const m of prepShadow.scopeMissed) L.push(`  - ${m.ts} · \`${m.repo}\` (${m.aLevel}->${m.bLevel})`);
  } else L.push('- 未传 `--scope` 漏项：无');
}
// §3.5 Closed-loop anti-decay red-light dashboard
const ad = toolTiming.antiDecay;
const prgComp = comp.get('pre_read_guard');
const rs = ad.readStats || { totalReads: 0, categories: {}, normalBehavior: {}, badReread: { postCompactDup: 0, exactSame: 0, total: 0, rate: 0 }, byRole: {} };
const readCats = rs.categories || {};
const repeatRate = ad.globalReads ? ad.globalRepeatReads / ad.globalReads : 0; // legacy raw same-file repeat (kept for compat only)
const extraRate = ad.globalReads ? ad.globalExtraReads / ad.globalReads : 0;
const badRereadCount = rs.badReread ? rs.badReread.total : ((readCats.postCompactDup || 0) + (readCats.exactSame || 0));
const badRereadRate = rs.totalReads ? badRereadCount / rs.totalReads : 0;
const redRepeat = badRereadRate > 0.30;
const a1HitRate = antiExtra.a1Eligible ? antiExtra.launchesWithA1 / antiExtra.a1Eligible : null;
const revDiffRate = ad.reviewSidsSeen.size ? ad.reviewSidsGitDiff.size / ad.reviewSidsSeen.size : 0;
const redPack = antiExtra.oversizedPacks.length > 0;
const redRevDiff = ad.reviewSidsSeen.size > 0 && revDiffRate > 0;
const redA1 = antiExtra.a1Eligible > 0 && a1HitRate < 0.5;
const benchSkillRate = ad.benchSidsSeen.size ? ad.benchSidsSkill.size / ad.benchSidsSeen.size : null;
const redBenchSkill = ad.benchSidsSeen.size > 0 && benchSkillRate < 0.5;
const redBenchPoll = ad.benchPollCalls > 0;
const redRepeatPin = antiExtra.repeatPins.length > 0;
L.push('', '### 3.5 防失效闭环红灯区（4 项硬指标）', '',
  '| 指标 | 当前观测 | 阈值/红灯 | 状态 |',
  '|---|---|---|:-:|',
  `| 1. Hook 切片反效果 | \`pre_read_guard\` 触发 ${prgComp?.triggers || 0} 次（拦截 ${prgComp?.active || 0}）；真实唯一 assistant Read **${rs.totalReads || 0}**（与 globalReads 对账 ${rs.reconcilesToGlobalReads ? 'OK' : 'DIFF'}）：bad reread = postCompactDup **${readCats.postCompactDup || 0}** + exactSame **${readCats.exactSame || 0}** = **${badRereadCount}（${(badRereadRate * 100).toFixed(1)}%）**；正常行为单列：pagination ${readCats.pagination || 0} / postEditRecheck ${readCats.postEditRecheck || 0} / pre_read_guard slicing ${rs.normalBehavior?.preReadGuardSlicing || 0}（切片拦截 ${readCats.preReadGuardBlocked || 0} + 同代重切 ${readCats.preReadGuardReslice || 0}；duplicate 拦截 ${readCats.preReadGuardDupBlocked || 0} 不计正常切片/坏重读分子）；其他：firstRead ${readCats.firstRead || 0} / fullCoveredSubrange ${readCats.fullCoveredSubrange || 0} / overlapOther ${readCats.overlapOther || 0} / otherRead ${readCats.otherRead || 0} / errorOrNoResult ${readCats.errorOrNoResult || 0} | bad reread率 >30% 红灯（不含分页/改后复核/切片） | ${redRepeat ? '🔴' : '🟢'} |`,
  `| 2. A1 预处理 & 审查包劣化 | \`review_launch\` A1 廉价预备 **${antiExtra.launchesWithA1}/${antiExtra.a1Eligible}**${a1HitRate === null ? '' : `（${(a1HitRate * 100).toFixed(0)}%）`}（达阈值R1；skip ${antiExtra.a1Skipped} / fallback ${antiExtra.a1Fallback} / 未知或旧包 ${antiExtra.a1Unknown}；总审查包 ${antiExtra.launchesTotal}，含静态事实卡 ${antiExtra.launchesWithStaticCard}/${antiExtra.launchesTotal}）；审查包 ${antiExtra.packCount} 份（最大 ${(antiExtra.maxPackBytes / 1024).toFixed(1)}KB，>64KB **${antiExtra.oversizedPacks.length}** 份）；A3/A4 重跑 \`git diff\` **${ad.reviewSidsGitDiff.size}/${ad.reviewSidsSeen.size}（${(revDiffRate * 100).toFixed(1)}%）** | 包>64KB / A1<50% / 重跑diff 红灯 | ${(redPack || redA1 || redRevDiff) ? '🔴' : '🟢'} |`,
  `| 3. 压测/实机 Skill 复用与退化 | 实机压测/盲测会话 Skill 命中 **${ad.benchSidsSkill.size}/${ad.benchSidsSeen.size}**${benchSkillRate === null ? '' : `（${(benchSkillRate * 100).toFixed(0)}%）`}；手工 \`sleep/nvidia-smi/cnmon\` 轮询 **${ad.benchPollCalls}** 次（${ad.benchSidsPoll.size} 会话，其中调 Skill 后仍轮询 ${ad.benchPollAfterSkill} 次） | Skill<50% 或轮询>0 红灯 | ${(redBenchSkill || redBenchPoll) ? '🔴' : '🟢'} |`,
  `| 4. 定时播报重复/假置顶 | 扫描播报 ${antiExtra.broadcastsScanned} 期；连续两期无新 SHA/新事件仍重复置顶 **${antiExtra.repeatPins.length}** 项 | >0 红灯 | ${redRepeatPin ? '🔴' : '🟢'} |`);
L.push('', '- 读口径：bad reread 仅计 `postCompactDup + exactSame`；`postCompactDup` 是事后复盘重读观察值（不要求 Hook 在 compact 后继续拦截；新 Hook 在 compact 后清表并放行首读）。`pagination`/`postEditRecheck`/`pre_read_guard` 切片/`exactSame`/`postCompactDup` 均由真实 `tool_result` 成功/错误证据、真实 Edit/Write 成功结果、工具参数与实际返回行范围分类，不使用当前文件 mtime 推断历史“未改”。');
if (antiExtra.oversizedPacks.length) {
  L.push('', '- >64KB 审查包明细：' + antiExtra.oversizedPacks.slice(0, 5).map((x) => `\`${path.basename(x.path)}\` (${(x.bytes / 1024).toFixed(1)}KB)`).join(', '));
}
if (antiExtra.repeatPins.length) {
  L.push('- 播报重复置顶明细：');
  for (const rp of antiExtra.repeatPins.slice(0, 5)) L.push(`  - \`${rp.key}\` (${rp.from} -> ${rp.to}): ${cell(rp.sample, 72)}`);
}
L.push('', '## 4. 怎么提正确性', '');
L.push(`- 失败/拒绝/重试：${totals.badCalls}/${totals.calls}（${pct(totals.badCalls, totals.calls)}），浪费 ${usd(totals.badCost)}；error=true ${totals.err} · rejected=true ${totals.rej} · status!=200 ${totals.non200}${badStatus.size ? '（' + [...badStatus.entries()].sort((a, b) => b[1] - a[1]).slice(0, 4).map(([k, v]) => `${k}×${v}`).join(', ') + '）' : ''} · tries>1 ${totals.retry}`);
L.push(`- adhoc_or_unknown 盲区：${usd(bucketAgg.adhoc_or_unknown.cost)}（占比 ${pct(bucketAgg.adhoc_or_unknown.cost, totals.cost)}，${bucketAgg.adhoc_or_unknown.calls} calls / ${bucketAgg.adhoc_or_unknown.sessions.size} sessions；未映射 CSV 行 ${totals.unmapped}）；Top-5 未知会话：`);
for (const s of unknownTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.reason}）`);
L.push(`- Hook/Cron exit!=0 异常：${telFails.length ? '' : '无'}`);
for (const e of telFails.slice(0, 10)) L.push(`  - ${e.ts || '?'} · ${e.component || e.hook || e.source || '?'} · ${e.action || '?'} · exit=${e.exit}`);
L.push(`- 归因健康：provider session 映射 ${mappedRows}/${rowCount}（${pct(mappedRows, rowCount)}）；empty session 行 ${emptySession}；未映射 CSV 行 ${totals.unmapped}；多 Item 共享会话 ${conflicts} 个；DB 错误 ${dbErrors.length} 个`);
for (const e of dbErrors.slice(0, 10)) L.push(`  - ${cut(e, 180)}`);
const md = L.join('\n') + '\n', slim = (arr) => arr.map((s) => ({ session: sessLabel(s), role: s.role, bot: s.bot, cost: s.cost, calls: s.calls, reason: s.reason }));
const slimTurn = (r) => ({ session: sessLabel(r), sid: r.sid, bot: r.bot, isWorker: r.isWorker, state: r.state, calls: r.calls, asyncDispatches: r.asyncDispatches, e2eMs: r.e2e, ttftMs: r.ttft, genMs: r.gen, toolOrGapMs: r.toolOrGap });
const slimItemLat = (it) => ({ uid: it.uid, number: it.number, bot: it.bot, title: it.title, status: it.status, closedInWin: it.closedInWin, e2eMs: it.e2e, activeMs: it.active, waitingMs: it.waiting, needsYouMs: it.needs_you, otherGapMs: it.other_gap });
const readStatsJson = { ...rs, postCompactDupNote: 'retrospective re-read observation only; hook clears read table on compact and allows first post-compact read', metricDefinition: 'badReread = postCompactDup + exactSame (red-light numerator); pagination, postEditRecheck, pre_read_guard slicing excluded; evidence from real tool_result success/error, successful Edit/Write results, and args/returned line ranges (not current mtime)' };
const antiDecayJson = {
  hookCounterEffect: { preReadGuardTriggers: prgComp?.triggers || 0, preReadGuardActive: prgComp?.active || 0, globalReads: ad.globalReads, globalRepeatReads: ad.globalRepeatReads, globalExtraReads: ad.globalExtraReads, globalMultiFiles: ad.globalMultiFiles, repeatReadRate: repeatRate, extraReadRate: extraRate,
    totalReads: rs.totalReads || 0, paginationReads: readCats.pagination || 0, postEditRecheckReads: readCats.postEditRecheck || 0, preReadGuardSlicingReads: rs.normalBehavior?.preReadGuardSlicing || 0, preReadGuardBlockedReads: readCats.preReadGuardBlocked || 0, preReadGuardResliceReads: readCats.preReadGuardReslice || 0, preReadGuardDupBlockedReads: readCats.preReadGuardDupBlocked || 0, exactSameReads: readCats.exactSame || 0, postCompactDupReads: readCats.postCompactDup || 0, badRereadReads: badRereadCount, badRereadRate, readStats: readStatsJson, redLight: redRepeat },
  reviewPackDecay: { launchesTotal: antiExtra.launchesTotal, a1Eligible: antiExtra.a1Eligible, launchesWithA1: antiExtra.launchesWithA1, a1Skipped: antiExtra.a1Skipped, a1Fallback: antiExtra.a1Fallback, a1Unknown: antiExtra.a1Unknown, launchesWithStaticCard: antiExtra.launchesWithStaticCard, a1HitRate, packCount: antiExtra.packCount, maxPackBytes: antiExtra.maxPackBytes, oversizedPacks: antiExtra.oversizedPacks, reviewSessionsSeen: ad.reviewSidsSeen.size, reviewSessionsGitDiff: ad.reviewSidsGitDiff.size, reviewGitDiffRate: revDiffRate, redLight: redPack || redA1 || redRevDiff },
  benchSkillDecay: { benchSessionsSeen: ad.benchSidsSeen.size, benchSessionsSkill: ad.benchSidsSkill.size, skillHitRate: benchSkillRate, pollCalls: ad.benchPollCalls, pollSessions: ad.benchSidsPoll.size, pollCallsAfterSkill: ad.benchPollAfterSkill, redLight: redBenchSkill || redBenchPoll },
  broadcastRepeatPins: { broadcastsScanned: antiExtra.broadcastsScanned, repeatPinCount: antiExtra.repeatPins.length, repeatPins: antiExtra.repeatPins, redLight: redRepeatPin },
};
const data = { range: RANGE, ...(DATE_ARG ? { date: DATE_ARG } : {}), generatedAt: now.toISOString(), source: TEL, top: { ...totals, emptySession, mappedRows, cacheHitRate: hit(totals), tokens: totals.input + totals.output + totals.cw + totals.cr },
  conservation: { top: totals.cost, bucketsSum: bucketSum, delta, roleSum, roleDelta, workerTotalCost, workerMatSum, turnDeltaMs: turnDelta, itemDeltaMs: itemDelta },
  buckets: Object.fromEntries(BUCKETS.map((b) => [b, { cost: bucketAgg[b].cost, calls: bucketAgg[b].calls, badCalls: bucketAgg[b].badCalls, badCost: bucketAgg[b].badCost, sessions: bucketAgg[b].sessions.size }])),
  roles: Object.fromEntries(roleRows.map(([role, a]) => [role, { cost: a.cost, calls: a.calls, sessions: a.sessions, cacheHitRate: hit(a), topModels: topModelsText(a.models, a.cost, 2) }])),
  workerMatrix: Object.fromEntries(workerMatRows.map(([bot, row]) => [bot, row])),
  actionAnatomy,
  highCostSessions: highCostSess.map((s) => ({ session: sessLabel(s), role: s.role, bot: s.bot, cost: s.cost, calls: s.calls, cacheHitRate: hit(s), topModel: topModelsText(s.models, s.cost, 1) })),
  providers: Object.fromEntries(providers), models: Object.fromEntries(models.slice(0, 15)), topItems: topItemsOut.map((it) => ({ ...it, failRate: it.calls ? it.badCalls / it.calls : 0 })),
  automationTop: slim(autoTop), coordinatorTop: slim(coordTop), unknownTop: slim(unknownTop),
  latency: {
    turns: { summary: turnSummary, deltaMs: turnDelta, byBot: turnByBot, topSlow: topSlowTurns.map(slimTurn), topSlowCoordinators: topSlowCoordTurns.map(slimTurn) },
    items: { summary: itemSummary, closedSummary: closedItemSummary, openSummary: openItemSummary, deltaMs: itemDelta, topClosed: topClosedItems.map(slimItemLat), topOpen: topOpenItems.map(slimItemLat) },
    tools: { filesScanned: toolTiming.filesScanned, filesSkippedFuture: toolTiming.filesSkippedFuture, totalCalls: toolTiming.totalCalls, totalMs: toolTiming.totalMs, skippedLong: toolTiming.skippedLong, topTools: toolTiming.tools.slice(0, 15), topBash: toolTiming.bashTop.slice(0, 20) },
  },
  telemetry: { path: TEL, records: tel.length, components: Object.fromEntries(comp), failures: telFails },
  effectiveness: { cronAudit: cronEff, prepShadow, antiDecay: antiDecayJson },
  dbErrors, attribution: { rows: rowCount, mapped: mappedRows, unmapped: totals.unmapped, emptySession, mappingRate: rowCount ? mappedRows / rowCount : 1, conflicts, dbErrors } };
if (OUT) { fs.mkdirSync(path.dirname(path.resolve(OUT)), { recursive: true }); fs.writeFileSync(OUT, md); }
if (AS_JSON) process.stdout.write(JSON.stringify(data, null, 2) + '\n'); else if (!OUT) process.stdout.write(md);
