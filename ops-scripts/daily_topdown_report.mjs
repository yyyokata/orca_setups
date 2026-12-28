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
const pad = (n) => String(n).padStart(2, '0'), ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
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
const MAX_MAGPIE_RETRIES = 3;
const _retryBaseEnv = process.env.MAGPIE_RETRY_BASE_MS;
const MAGPIE_RETRY_BASE_MS = _retryBaseEnv != null && _retryBaseEnv !== '' && Number.isFinite(Number(_retryBaseEnv)) && Number(_retryBaseEnv) >= 0 ? Number(_retryBaseEnv) : 1000;
function streamCsv(csvArgs, onLine) {
  const label = csvArgs.join(' ');
  const maxAttempts = 1 + MAX_MAGPIE_RETRIES;
  return new Promise((resolve, reject) => {
    let attempt = 0;
    const scheduleRetry = () => setTimeout(run, MAGPIE_RETRY_BASE_MS * (2 ** (attempt - 1)));
    const run = () => {
      attempt++;
      let child; try { child = spawn(MAGPIE, ['usage', '--csv', ...csvArgs], { stdio: ['ignore', 'pipe', 'pipe'] }); } catch (e) { return attempt < maxAttempts ? scheduleRetry() : reject(e); }
      let stderr = '', linesSeen = 0, finished = false, timedOut = false, streamErr = null;
      const timer = setTimeout(() => { timedOut = true; child.kill('SIGKILL'); }, 90000);
      const rl = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
      const finish = (err) => { if (finished) return; finished = true; clearTimeout(timer); try { rl.close(); } catch (e) { noteErr('csv readline close', e); } err ? reject(err) : resolve(); };
      const retry = () => { if (attempt < maxAttempts && linesSeen === 0) { finished = true; clearTimeout(timer); try { rl.close(); } catch (e) { noteErr('csv retry close', e); } scheduleRetry(); return true; } return false; };
      rl.on('line', (line) => { if (finished) return; linesSeen++; try { onLine(line); } catch (e) { streamErr = e; child.kill('SIGKILL'); } });
      child.stderr.on('data', (d) => { if (stderr.length < 4000) stderr += d.toString(); });
      child.on('error', (e) => { if (!finished && !retry()) finish(new Error(`magpie usage --csv ${label} failed after ${attempt} attempts: ${e.message}`)); });
      child.on('close', (code, signal) => {
        if (finished) return;
        if (streamErr) return finish(streamErr);
        if (timedOut || code !== 0) return retry() || finish(new Error(`magpie usage --csv ${label} failed after ${attempt} attempts (${timedOut ? 'timeout 90000ms' : `rc=${code ?? signal}`}): ${stderr.trim().slice(0, 500)}`));
        finish(null);
      });
    };
    run();
  });
}

const provMap = new Map(), created = new Map(), labels = new Map(), automation = new Set(), homes = new Set();
const parents = new Map(), sessionUids = new Map(), chatUids = new Map(), dispatchLinks = new Map(), itemMeta = new Map();
const sessDir = new Map(), sessWs = new Map(), botById = new Map(), botByHome = new Map(), botByDir = new Map(), botByWs = new Map();
const dispatchesByCreator = new Map(), rawTurns = [], winItems = [], itemEventsByUid = new Map(), callsBySid = new Map();
const addSet = (m, k, v) => { if (!k || !v) return; if (!m.has(k)) m.set(k, new Set()); m.get(k).add(v); };
const noteErr = (scope, e) => dbErrors.push(`${scope}: ${e && e.message ? e.message : String(e)}`);
function withDb(name, file, fn) {
  let db; try { db = new DatabaseSync(file, { readOnly: true }); db.exec('PRAGMA busy_timeout = 5000'); } catch (e) { noteErr(`open ${name}`, e); return; }
  try { fn(db); } catch (e) { noteErr(`${name} query`, e); } finally { try { db.close(); } catch (e) { noteErr(`close ${name}`, e); } }
}
withDb('agent-session-domain.db', path.join(ORCA, 'agent-session-domain.db'), (db) => {
  for (const r of db.prepare('SELECT session_id, record_json FROM agent_session_records').all()) {
    let j; try { j = JSON.parse(r.record_json); } catch (e) { noteErr('agent_session_records json', e); continue; }
    created.set(r.session_id, num(j.createdAt)); if (j.conversationName) labels.set(r.session_id, String(j.conversationName));
    if (j.launchDirectory) sessDir.set(r.session_id, String(j.launchDirectory));
    if (j.location?.workspaceId) sessWs.set(r.session_id, String(j.location.workspaceId));
    for (const l of j.providerHandleChain || []) if (l?.handle?.sessionId) provMap.set(l.handle.sessionId, r.session_id);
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
  for (const r of db.prepare("SELECT session_id FROM bot_conversation_acts_for WHERE automation_id IS NOT NULL AND automation_id != ''").all()) automation.add(r.session_id);
  for (const d of db.prepare('SELECT id, assignee_orca_session_id, creator_orca_session_id, origin_ref, created_at, dispatched_at FROM dispatch_contexts').all()) {
    const w = d.assignee_orca_session_id, c = d.creator_orca_session_id; if (!w) continue;
    if (typeof d.origin_ref === 'string' && d.origin_ref.startsWith('bot-item:')) addSet(sessionUids, w, d.origin_ref.slice(9));
    for (const u of dispatchLinks.get(d.id) || []) addSet(sessionUids, w, u);
    if (c && c !== w) {
      if (!parents.has(w)) parents.set(w, c);
      const ds = parseUtc(d.dispatched_at || d.created_at);
      if (Number.isFinite(ds)) {
        let arr = dispatchesByCreator.get(c); if (!arr) { arr = []; dispatchesByCreator.set(c, arr); }
        arr.push(Math.round(ds));
      }
    }
  }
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
  for (const r of db.prepare('SELECT payload FROM profile_state_automation_runs').all()) { try { const j = JSON.parse(r.payload); for (const k of ['chatSessionId', 'terminalSessionId', 'sessionId']) if (j[k]) automation.add(j[k]); } catch (e) { noteErr('automation_runs payload', e); } }
});
const botResolved = new Map();
function resolveBot(sid, seen = new Set()) {
  if (!sid) return 'other'; if (botResolved.has(sid)) return botResolved.get(sid); if (seen.has(sid)) return 'other';
  seen.add(sid);
  let out = botByHome.get(sid) || botByDir.get(sessDir.get(sid)) || botByWs.get(sessWs.get(sid));
  if (!out) { const p = parents.get(sid); out = p ? resolveBot(p, seen) : 'other'; }
  seen.delete(sid); botResolved.set(sid, out); return out;
}
const laPath = path.join(ORCA, 'bot-look-around.json');
if (fs.existsSync(laPath)) { try { const la = JSON.parse(fs.readFileSync(laPath, 'utf8')); for (const b of Object.values(la.bots || {})) { for (const r of b.runs || []) if (r.sessionId) automation.add(r.sessionId); for (const s of b.suggestions || []) if (s.runSessionId) automation.add(s.runSessionId); } } catch (e) { noteErr('bot-look-around.json', e); } }
const resolved = new Map(); let conflicts = 0;
function resolve(sid, stack = new Set()) {
  if (resolved.has(sid)) return resolved.get(sid); if (stack.has(sid)) return { bucket: 'adhoc_or_unknown', reason: 'cycle' };
  stack.add(sid);
  const du = sessionUids.get(sid) || new Set(), cu = chatUids.get(sid) || new Set(), items = new Set([...du, ...cu]);
  let out;
  if (homes.has(sid)) out = { bucket: 'coordinator_shared', reason: 'bot_home' };
  else if (items.size > 1) { out = { bucket: 'coordinator_shared', reason: 'multi_item_shared' }; conflicts++; }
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
  totals.cost += r.cost; totals.calls++; totals.input += r.input; totals.output += r.output; totals.cw += r.cw; totals.cr += r.cr; totals.reasoning += r.reasoning;
  if (r.bad) { totals.badCalls++; totals.badCost += r.cost; }
  if (r.err) totals.err++; if (r.rej) totals.rej++; if (r.status && r.status !== '200') { totals.non200++; badStatus.set(r.status, (badStatus.get(r.status) || 0) + 1); } if (r.tries > 1) totals.retry++;
  if (info.bucket === 'item_direct' && info.itemUid) bump(itemAgg, info.itemUid, r);
  bump(modelAgg, `${r.model}|${r.effort || '-'}`, r); bump(provAgg, r.provider, r);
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
for (const e of dbErrors) console.error(`[db] ${e}`);
const comp = new Map();
for (const e of tel) {
  const c = String(e.component || 'unknown'); let s = comp.get(c); if (!s) { s = { triggers: 0, active: 0, bytes: 0, fail: 0, actions: {} }; comp.set(c, s); }
  s.triggers++; const a = String(e.action || ''); s.actions[a] = (s.actions[a] || 0) + 1; if (!['pass', 'noop'].includes(a)) s.active++;
  const bs = Number(e.bytes_saved); if (Number.isFinite(bs) && bs > 0) s.bytes += bs; if (Number(e.exit) !== 0) s.fail++;
}
const telFails = tel.filter((e) => Number(e.exit) !== 0);
const usd = (n) => `$${n.toFixed(4)}`, pct = (n, d) => `${d ? ((n / d) * 100).toFixed(1) : '0.0'}%`;
const hit = (a) => { const d = a.input + a.cr + a.cw; return d ? a.cr / d : 0; };
const cut = (s, n) => { s = String(s || '').replace(/\s+/g, ' '); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
const cell = (s, n) => cut(s, n).replace(/\|/g, '｜');
const provLabel = (p) => String(PROVIDER_LABELS[p] ?? p), sortCost = (m) => [...m.entries()].sort((a, b) => b[1].cost - a[1].cost);
const models = sortCost(modelAgg), providers = sortCost(provAgg);
const topItemsOut = sortCost(itemAgg).slice(0, 10).map(([uid, a]) => { const m = itemMeta.get(uid) || { number: '?', title: uid }; return { uid, number: m.number, title: m.title, ...a }; });
const sessRows = [...sessAgg.entries()].map(([key, a]) => ({ key, ...a }));
const autoTop = sessRows.filter((s) => s.bucket === 'automation_ops').sort((a, b) => b.cost - a.cost).slice(0, 8), coordTop = sessRows.filter((s) => s.bucket === 'coordinator_shared').sort((a, b) => b.cost - a.cost).slice(0, 6), unknownTop = sessRows.filter((s) => s.bucket === 'adhoc_or_unknown').sort((a, b) => b.cost - a.cost).slice(0, 5);
const lowModels = models.filter(([, a]) => a.calls >= 20).sort((a, b) => hit(a[1]) - hit(b[1])).slice(0, 5), lowSess = sessRows.filter((s) => s.calls >= 20).sort((a, b) => hit(a) - hit(b)).slice(0, 5);
const sessLabel = (s) => s.sid ? `${s.sid.slice(0, 8)}${s.label ? ' ' + cut(s.label, 34) : ''}` : s.raw ? `unmapped:${s.raw.slice(0, 8)}` : '(empty session)';
const hookComps = [...comp.keys()].filter((k) => !k.startsWith('cron_')), cronComps = [...comp.keys()].filter((k) => k.startsWith('cron_'));
const actionsText = (s) => Object.entries(s.actions).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}=${v}`).join(', ') || '-';
const winLabel = DATE_ARG ? `date ${DATE_ARG}（本地 00:00~24:00）` : RANGE === 'today' ? `today（本地 ${ymd(now)} 00:00 起）` : RANGE === 'yesterday' ? `yesterday（本地 ${ymd(new Date(dayStart(-1)))} 00:00~24:00）` : '7d（近 7 日）';
const L = [];
L.push(`# 每日 Top-Down 运维报告 · ${RANGE}`, '', `- 生成时间：${now.toLocaleString('sv-SE', { hour12: false })} · 区间：${winLabel}`,
  `- Top 总账：${usd(totals.cost)} · calls=${totals.calls} · tokens=${totals.input + totals.output + totals.cw + totals.cr}（in=${totals.input} out=${totals.output} cache_w=${totals.cw} cache_r=${totals.cr}）· 缓存命中率=${(hit(totals) * 100).toFixed(2)}%`,
  `- 守恒校验: Top=${usd(totals.cost)} | 4桶合计=${usd(bucketSum)} | Δ=$${delta.toFixed(6)}`,
  `- 耗时守恒: 交互级 ${turnSummary.turns} 轮 E2E=${dur(turnSummary.e2e)} Δ=${turnDelta}ms | 任务级 ${itemSummary.count} 条 E2E=${dur(itemSummary.e2e)} Δ=${itemDelta}ms`, '');
L.push('## 1. 每分钱花在哪', '', '| 桶 | 费用 | 占比 | 调用 | 失败/重试率 | 会话数 |', '|---|---:|---:|---:|---:|---:|');
for (const b of BUCKETS) { const a = bucketAgg[b]; L.push(`| ${b} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.calls} | ${pct(a.badCalls, a.calls)} | ${a.sessions.size} |`); }
L.push(`| **合计** | **${usd(bucketSum)}** | 100.0% | ${totals.calls} | ${pct(totals.badCalls, totals.calls)} | - |`, '', 'Provider 分布：', '', '| Provider | 费用 | 占比 | 调用 | 缓存命中率 |', '|---|---:|---:|---:|---:|');
for (const [p, a] of providers) L.push(`| ${cell(provLabel(p), 28)} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.calls} | ${(hit(a) * 100).toFixed(1)}% |`);
L.push('', '模型×档位 Top 10：', '', '| 模型 | effort | 费用 | 占比 | 调用 | 缓存命中率 |', '|---|---|---:|---:|---:|---:|');
for (const [k, a] of models.slice(0, 10)) { const [m, e] = k.split('|'); L.push(`| ${cell(m, 36)} | ${e} | ${usd(a.cost)} | ${pct(a.cost, totals.cost)} | ${a.calls} | ${(hit(a) * 100).toFixed(1)}% |`); }
L.push('', 'Top-10 最贵 Item（item_direct）：', '', '| Item | 标题 | 费用 | 调用 | 失败/重试率 |', '|---|---|---:|---:|---:|');
for (const it of topItemsOut) L.push(`| #${it.number} | ${cell(it.title, 48)} | ${usd(it.cost)} | ${it.calls} | ${pct(it.badCalls, it.calls)} |`);
L.push('', '## 2. 怎么省', '');
L.push(`- 缓存命中率低谷模型×档位（calls>=20）：${lowModels.length ? '' : '无'}`);
for (const [k, a] of lowModels) { const [m, e] = k.split('|'); L.push(`  - ${m} [${e}]: hit=${(hit(a) * 100).toFixed(1)}% · calls=${a.calls} · cost=${usd(a.cost)}`); }
L.push(`- 缓存命中率低谷会话（calls>=20）：${lowSess.length ? '' : '无'}`);
for (const s of lowSess) L.push(`  - ${sessLabel(s)}: hit=${(hit(s) * 100).toFixed(1)}% · calls=${s.calls} · cost=${usd(s.cost)} · ${s.bucket}`);
L.push(`- 失败/重试浪费：${usd(totals.badCost)}（${totals.badCalls} 次，占 calls ${pct(totals.badCalls, totals.calls)}）；error=true ${totals.err} · rejected=true ${totals.rej} · status!=200 ${totals.non200} · tries>1 ${totals.retry}`);
const autoAgg = bucketAgg.automation_ops, coordAgg = bucketAgg.coordinator_shared;
L.push(`- automation_ops Top 运维税：${usd(autoAgg.cost)}（占比 ${pct(autoAgg.cost, totals.cost)}，${autoAgg.calls} calls / ${autoAgg.sessions.size} sessions）`);
for (const s of autoTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.reason}）`);
L.push(`- coordinator_shared 总控台占比：${usd(coordAgg.cost)}（占比 ${pct(coordAgg.cost, totals.cost)}，${coordAgg.calls} calls / ${coordAgg.sessions.size} sessions）`);
for (const s of coordTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.reason}）`);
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
L.push('', '### 3.3 Hook / Cron Telemetry', '', `Telemetry 区间：${winLabel} · 来源 \`${TEL}\` · 命中 ${tel.length} 条${fs.existsSync(TEL) ? '' : '（文件不存在，按 0 条降级）'}`, '');
if (!comp.size) L.push('（无 telemetry 记录）');
else {
  L.push('Hook 打点：', '', '| Hook | 触发 | 拦截/截断/注入 | 拦截覆盖率 | bytes_saved | 失败(exit!=0) | action 分布 |', '|---|---:|---:|---:|---:|---:|---|');
  for (const c of hookComps) { const s = comp.get(c); L.push(`| ${c} | ${s.triggers} | ${s.active} | ${pct(s.active, s.triggers)} | ${s.bytes.toLocaleString('en-US')} | ${s.fail} | ${actionsText(s)} |`); }
  L.push('', 'Cron 执行统计：', '', '| Cron | 执行次数 | 失败(exit!=0) | action 分布 | bytes_saved |', '|---|---:|---:|---|---:|');
  for (const c of cronComps) { const s = comp.get(c); L.push(`| ${c} | ${s.triggers} | ${s.fail} | ${actionsText(s)} | ${s.bytes.toLocaleString('en-US')} |`); }
}
L.push('', '## 4. 怎么提正确性', '');
L.push(`- 失败/拒绝/重试：${totals.badCalls}/${totals.calls}（${pct(totals.badCalls, totals.calls)}），浪费 ${usd(totals.badCost)}；error=true ${totals.err} · rejected=true ${totals.rej} · status!=200 ${totals.non200}${badStatus.size ? '（' + [...badStatus.entries()].sort((a, b) => b[1] - a[1]).slice(0, 4).map(([k, v]) => `${k}×${v}`).join(', ') + '）' : ''} · tries>1 ${totals.retry}`);
L.push(`- adhoc_or_unknown 盲区：${usd(bucketAgg.adhoc_or_unknown.cost)}（占比 ${pct(bucketAgg.adhoc_or_unknown.cost, totals.cost)}，${bucketAgg.adhoc_or_unknown.calls} calls / ${bucketAgg.adhoc_or_unknown.sessions.size} sessions；未映射 CSV 行 ${totals.unmapped}）；Top-5 未知会话：`);
for (const s of unknownTop) L.push(`  - ${sessLabel(s)}：${usd(s.cost)} / ${s.calls} calls（${s.reason}）`);
L.push(`- Hook/Cron exit!=0 异常：${telFails.length ? '' : '无'}`);
for (const e of telFails.slice(0, 10)) L.push(`  - ${e.ts || '?'} · ${e.component || '?'} · ${e.action || '?'} · exit=${e.exit}`);
L.push(`- 归因健康：provider session 映射 ${mappedRows}/${rowCount}（${pct(mappedRows, rowCount)}）；empty session 行 ${emptySession}；未映射 CSV 行 ${totals.unmapped}；多 Item 共享会话 ${conflicts} 个；DB 错误 ${dbErrors.length} 个`);
for (const e of dbErrors.slice(0, 10)) L.push(`  - ${cut(e, 180)}`);
const md = L.join('\n') + '\n', slim = (arr) => arr.map((s) => ({ session: sessLabel(s), cost: s.cost, calls: s.calls, reason: s.reason }));
const slimTurn = (r) => ({ session: sessLabel(r), sid: r.sid, bot: r.bot, isWorker: r.isWorker, state: r.state, calls: r.calls, asyncDispatches: r.asyncDispatches, e2eMs: r.e2e, ttftMs: r.ttft, genMs: r.gen, toolOrGapMs: r.toolOrGap });
const slimItemLat = (it) => ({ uid: it.uid, number: it.number, bot: it.bot, title: it.title, status: it.status, closedInWin: it.closedInWin, e2eMs: it.e2e, activeMs: it.active, waitingMs: it.waiting, needsYouMs: it.needs_you, otherGapMs: it.other_gap });
const data = { range: RANGE, ...(DATE_ARG ? { date: DATE_ARG } : {}), generatedAt: now.toISOString(), source: TEL, top: { ...totals, emptySession, mappedRows, cacheHitRate: hit(totals), tokens: totals.input + totals.output + totals.cw + totals.cr },
  conservation: { top: totals.cost, bucketsSum: bucketSum, delta, turnDeltaMs: turnDelta, itemDeltaMs: itemDelta },
  buckets: Object.fromEntries(BUCKETS.map((b) => [b, { cost: bucketAgg[b].cost, calls: bucketAgg[b].calls, badCalls: bucketAgg[b].badCalls, badCost: bucketAgg[b].badCost, sessions: bucketAgg[b].sessions.size }])),
  providers: Object.fromEntries(providers), models: Object.fromEntries(models.slice(0, 15)), topItems: topItemsOut.map((it) => ({ ...it, failRate: it.calls ? it.badCalls / it.calls : 0 })),
  automationTop: slim(autoTop), coordinatorTop: slim(coordTop), unknownTop: slim(unknownTop),
  latency: {
    turns: { summary: turnSummary, deltaMs: turnDelta, byBot: turnByBot, topSlow: topSlowTurns.map(slimTurn), topSlowCoordinators: topSlowCoordTurns.map(slimTurn) },
    items: { summary: itemSummary, closedSummary: closedItemSummary, openSummary: openItemSummary, deltaMs: itemDelta, topClosed: topClosedItems.map(slimItemLat), topOpen: topOpenItems.map(slimItemLat) },
  },
  telemetry: { path: TEL, records: tel.length, components: Object.fromEntries(comp), failures: telFails },
  dbErrors, attribution: { rows: rowCount, mapped: mappedRows, unmapped: totals.unmapped, emptySession, mappingRate: rowCount ? mappedRows / rowCount : 1, conflicts, dbErrors } };
if (OUT) { fs.mkdirSync(path.dirname(path.resolve(OUT)), { recursive: true }); fs.writeFileSync(OUT, md); }
if (AS_JSON) process.stdout.write(JSON.stringify(data, null, 2) + '\n'); else if (!OUT) process.stdout.write(md);
