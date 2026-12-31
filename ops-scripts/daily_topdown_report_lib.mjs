// Pure role-classification, bench-skill and anti-decay aggregation helpers
// shared by daily_topdown_report.mjs and its regression tests.

export const BCAST_DEV_EXCL_RE = /整改|脚本化|验收|测试|实测|验证|提速|降本|优化|改造|修复/;
export const FORMAL_BCAST_RE = /^(?:\d{4}-\d{2}-\d{2}\s+)?\d{1,2}:\d{2}\s*全队事务播报/;
export function isFormalBroadcast(bm, { parents = new Map(), dispatchMeta = new Map(), automation = new Set() } = {}) {
  if (!bm || parents.has(bm.sid) || dispatchMeta.has(bm.sid)) return false;
  const name = String(bm.name || '');
  if (BCAST_DEV_EXCL_RE.test(name)) return false;
  return FORMAL_BCAST_RE.test(name) || automation.has(bm.sid);
}
export const BENCH_ROLE = 'Worker:实机压测/环境/盲测';
export const BENCH_RE = /压测|实机|真机|盲测|火焰图|环境准备|沙箱执行|沙箱复验|动态e2e|benchmark|perf[_-]?bench|perf\s*job|gpu\d|mlu\d|trace.*实证|端到端盲测|压力测试|写边界实核|写边界实测|性能实证/;
const EXPLICIT_REV_RE = /\baction:a[34]\b|\ba[34]\b|二审|三审|复审|第[2-9]轮.*审|rerun.*review|终审|初审|盲审|独立审阅|对抗审阅|代码审查|代码审阅|code review|gap sweep|verify|verdict|裁决|主审|增量复核|增量主审/;
const DEV_TOOL_RE = /静态审查|审查输入|审阅工具包|强模型审阅|修复|整改|清零|收敛|补丁|重写|实现|瘦身|编码|开发|部署|发布|按\s*a[34]/;
const stripReviewScope = (s) => String(s || '').toLowerCase().replace(/\b(?:review|scope):[^\]|\s]+/gi, ' ');
const HW_TARGET_RE = /(?:\bl20\b|\bgpu\s*\d+\b|\bmlu\s*\d+\b)/i;
const HW_PROTOCOL_RE = /(?:\b(?:abba|abccba)\b|(?:对称)?(?:六|4|6)\s*臂|实机(?:压测|实测|采集)|真机(?:压测|实测|采集)|nsys\s*实机|远端压测)/i;
const HW_ROLE_RE = /(?:机械执行与(?:数据)?采集器|机械执行与事实采集|高轮次机械执行|纯机械执行与数据采集器|A2\s*执行与事实采集\s*Worker|执行端到端远端压测)/;
const HW_TASK_ORDER_RE = /任务[:：]\s*在\s*(?:L20[^\n]{0,40})?GPU\s*\d+[^\n]{0,500}(?:对称\s*)?(?:ABBA|ABCCBA|(?:4|6|六)\s*臂)[^\n]{0,100}(?:实测|压测)[^\n]{0,80}清场/is;
const NO_HW_RE = /(?:不启实机|不触实机|绝不连远端|绝不连远端机|非真实硬件|真实\s*gpu.{0,20}未联调|不把未验证硬件|不运行\s*(?:GPU|负载|压测|远端压测)|不执行(?:硬件|实机|压测|GPU|负载)|不连接\s*(?:GPU|远端|远程)|不登录\s*(?:远端|GPU)|不下载[^\n。；]{0,20}(?:GPU|部署)|(?:严禁|绝不|不)[^\n。；]{0,16}(?:重跑压测|运行远端压测|perf[^\n。；]{0,10}ABBA\s*压测)|而非实机压测)/i;
const NON_HW_LOCAL_TASK_RE = /CAS\s*原子上线|零外发真机|真机惊舟|Skill\s*路由[^\n]{0,40}窄修|隔离强审/i;
const BENCH_TOOLING_RE = /(?:bench_runner|bench[-_ ]?runner|压测\s*runner|0-token\s*runner)/i;
const HW_TOOL_EXEC_RE = /(?:调用|使用|通过|借助|运行)\s*(?:bench_runner|bench[-_ ]?runner|压测\s*runner|0-token\s*runner)/i;
const HW_DIRECT_EXEC_RE = /(?:执行|做|跑|完成)[^\n。；]{0,12}(?:对称\s*)?(?:ABBA|ABCCBA|(?:4|6|六)\s*臂)\s*(?:实机|真机)?\s*(?:压测|实测|采集)/i;
const BLIND_CTX_RE = /(?:A\/B\s*盲测对照实验|作为[^\n。]{0,50}盲测审查|独立单席[^\n。]{0,30}盲测审查)/i;
const READONLY_RESEARCH_RE = /(?:只读(?:轻量)?(?:调研|根因诊断|诊断|分析|核查)|只读诊断师|只读调研|源码调研|只读分析与裁决|根因诊断与.{0,12}报告|方案设计|方案定稿|前置只读|绝不连远端机|不运行远端压测|绝不重跑压测)/i;
const READONLY_CONTEXT_RE = /(?:只读|调研|诊断|分析|研究|方案|设计|定稿|裁决|绝不连远端机|不启实机|不触实机|不运行远端压测|绝不重跑压测)/i;
const IMPLEMENTATION_RE = /(?:实现|实施|修复|整改|补丁|编码|重构|重写|开发|裁剪|交付|验收|架构)/;

export const BENCH_SKILL_RE = /serving|perf|helper|benchmark|nsys|jump|remote[-_]?session|experiment|sandbox|cli[-_]?test|gpu|cluster/i;

export function benchSkillNameFromReadPath(filePath) {
  const m = String(filePath || '').replace(/\\/g, '/').match(/(?:^|\/)([^/]+)\/SKILL\.md$/i);
  return m ? m[1] : '';
}

export function isBenchSkillName(name) {
  const n = String(name || '').trim();
  return Boolean(n) && BENCH_SKILL_RE.test(n);
}

export function isProjectWorkspace(ws) {
  const raw = String(ws || '').trim();
  const p = raw.replace(/^[^:]*::/, '');
  return p.startsWith('/') && !/(?:^|\/)\.orca\/bots(?:\/|$)/.test(raw);
}

const POST_APPROVAL_WORD_RE = /强审(?:清零|通过)|独立审查清零|过审|复核通过|已审过|已授权|授权推送/;
const POST_APPROVAL_ACT_RE = /推|push|mr|ci|部署|上线|交付|合入|merge/i;
const POST_APPROVAL_EXACT_RE = /精确\s*(?:lease\s*)?推|推原\s*draft|推送\s*draft|cas\s*原子(?:上线|同装|部署)|原子上线|脱敏同步并推/i;
const POST_APPROVAL_REWORK_RE = /返工|续修|修复|修\s*p[01]|rework|fix\s*p[01]|二改|补改|排查|失败/i;
const FIRST_ROUND_REWORK_RE = /返工|续修|修复审阅|修\s*p[01]|rework|fix\s*p[01]|二改|补改|按\s*a[34]\s*(?:终裁|裁决|确认)/i;
const FOLLOWUP_DELIVERY_ACT_RE = /授权推送|推送|建\s*mr|创建\s*mr|合入|部署|上线|交割|\bpush\b|\bmerge\b/i;
const NEGATED_ACTION_PREFIX_RE = /(?:无需|不需要|不用|不得|不可|不要|不能|不建|未建|不创建|未创建|禁止|严禁|暂停|停止|取消|暂缓|暂不|不再|尚未|没有|未|不|勿|别|无)\s*$/;
const FOLLOWUP_DELIVERY_BLOCK_RE = /返工|续修|修复|修\s*p[01]|整改|清零|rework|fix\s*p[01]|二改|补改|排查|失败/i;
function hasUnnegatedAction(title, re) {
  const g = new RegExp(re.source, re.flags.includes('g') ? re.flags : `${re.flags}g`);
  for (const m of title.matchAll(g)) {
    const before = title.slice(Math.max(0, m.index - 12), m.index);
    if (!NEGATED_ACTION_PREFIX_RE.test(before)) return true;
  }
  return false;
}

export function classifyRole(s, dmOverride = null, ctx = {}) {
  const {
    homes = new Set(), parents = new Map(), dispatchMeta = new Map(),
    automation = new Set(),
    autoNameById = new Map(), autoNameBySid = new Map(),
    lookupRevEntry = () => null, revRoleFromEntry = () => '',
    dispatchTimeline = new Map(),
  } = ctx || {};
  if (!s.sid) return '未绑定/外部会话';
  if (homes.has(s.sid)) return '协调:Home';
  if (!parents.has(s.sid) && !dispatchMeta.has(s.sid)) {
    const an = autoNameById.get(autoNameBySid.get(s.sid) || '') || autoNameBySid.get(s.sid) || '';
    const txt = `${an} ${s.label || ''}`.toLowerCase();
    const isDigest = /(?:日报|周报|早报|晚报|播报|复盘|daily|digest|summary|brief|(?:daily|weekly)\s+review)/.test(txt) && !/巡检|监控|守望|清理|同步|巡查|canary|patrol|watch|cleanup|sync|audit/.test(txt);
    if (s.bucket === 'automation_ops') return isDigest ? '协调:定时播报' : '协调:周期巡检';
    if (!BCAST_DEV_EXCL_RE.test(txt) && /全队事务播报|定时播报|日报播报|每日全天.*复盘/.test(txt)) return '协调:定时播报';
    const label = String(s.label || '');
    const isAutomation = automation.has(s.sid) || autoNameBySid.has(s.sid);
    if (!isAutomation) {
      const action = label.match(/(?:^|[\[|\s])action:a([1-4])(?=$|[\]|\s])/i)?.[1];
      if (action && s.hasWorkerDispatch === true && Number(s.humanMsgs) === 0) {
        const round = Number(label.match(/(?:^|[\[|\s])round:r?(\d+)\+?(?=$|[\]|\s])/i)?.[1] || 0);
        if (action === '1') return 'Worker:A1调研';
        if (action === '2') return 'Worker:A2编码首轮';
        return round >= 2 ? 'Worker:R2+复审' : (action === '4' ? 'Worker:A4终审' : 'Worker:A3初审');
      }
      const hasExplicitTag = /(?:^|[\[|\s])(?:action|review|round):/i.test(label);
      if (!hasExplicitTag && s.bot === 'other' && isProjectWorkspace(s.workspace)
        && /(?:fast-model|deepseek)/i.test(String(s.primaryModel || ''))
        && Number(s.humanMsgs) === 0 && s.hasWorkerDispatch === true && s.multiTurn === true) return 'Worker:A2编码首轮';
    }
    return '协调:独立专项';
  }
  const dm = dmOverride || dispatchMeta.get(s.sid);
  const rawTagSrc = `${dm?.title || ''} ${dm?.specHead || ''}`.toLowerCase();
  const dmTitle = stripReviewScope(dm?.title);
  const dmSpec = stripReviewScope(dm?.specHead);
  const tagSrc = `${dmTitle} ${dmSpec}`;
  const clean = stripReviewScope((dm?.title || dm?.specHead) ? `${dm?.title || ''} ${dm?.specHead || ''}` : (s.label || ''));
  const titleForRework = (dmTitle && dmTitle.trim() && dmTitle.trim() !== 'new messages') ? dmTitle : clean;
  const fullSourceRaw = `${dm?.title || ''}\n${dm?.specFull || dm?.specHead || ''}`;
  const taskFormRaw = `${dm?.title || ''}\n${dm?.specHead || ''}`;
  const hasHwTarget = HW_TARGET_RE.test(fullSourceRaw);
  const hasHwProtocol = HW_PROTOCOL_RE.test(fullSourceRaw);
  const hasNoHw = NO_HW_RE.test(fullSourceRaw);
  const isBlindCodeReview = /盲测/.test(fullSourceRaw) && BLIND_CTX_RE.test(fullSourceRaw);
  const isReadOnlyResearch = READONLY_RESEARCH_RE.test(taskFormRaw) && READONLY_CONTEXT_RE.test(taskFormRaw);
  const isBenchImplementation = BENCH_TOOLING_RE.test(fullSourceRaw) && (IMPLEMENTATION_RE.test(`${dm?.title || ''} ${dm?.specHead || ''}`) || hasNoHw);
  const hwExecSignal = HW_ROLE_RE.test(fullSourceRaw) || HW_TASK_ORDER_RE.test(fullSourceRaw) || HW_TOOL_EXEC_RE.test(fullSourceRaw) || HW_DIRECT_EXEC_RE.test(fullSourceRaw);
  const hasPositiveHwExec = !hasNoHw && !isBlindCodeReview && !isReadOnlyResearch && !isBenchImplementation && hasHwTarget && hasHwProtocol && hwExecSignal;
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
  const postApprovalTitle = (POST_APPROVAL_WORD_RE.test(titleForRework) && hasUnnegatedAction(titleForRework, POST_APPROVAL_ACT_RE))
    || hasUnnegatedAction(titleForRework, POST_APPROVAL_EXACT_RE);
  const deliveryFollowUp = Boolean(dm?.isFollowUp) && hasUnnegatedAction(titleForRework, FOLLOWUP_DELIVERY_ACT_RE)
    && !FOLLOWUP_DELIVERY_BLOCK_RE.test(titleForRework);
  const isPostApprovalFollowUp = (postApprovalTitle || deliveryFollowUp) && !POST_APPROVAL_REWORK_RE.test(titleForRework);
  const isRework = (dm?.isFollowUp || dm?.isRetry)
    ? !isPostApprovalFollowUp
    : FIRST_ROUND_REWORK_RE.test(titleForRework);
  const legacyPostApproval = Boolean(dm?.isFollowUp) && /授权推送|推送|建\s*mr|创建\s*mr|合入|部署|上线|收尾|交割|\bpush\b|\bmerge\b/.test(tagSrc) && !/返工|修复|修p[01]|整改|清零|rework/.test(tagSrc);
  const legacyRework = Boolean((dm?.isFollowUp && !legacyPostApproval) || dm?.isRetry) || /返工|续修|修复审阅|修p0|修p1|rework|fix\s*p[01]|二改|补改|补齐|整改|清零|收敛/.test(clean);
  const hasExpRev = EXPLICIT_REV_RE.test(clean);
  const hasExplicitCodeReview = /\[review:l[1-3]\]/i.test(rawTagSrc) || /代码审|code review|初审|盲审|终审|独立审阅|对抗审阅|verdict|gap sweep|subject\s*find|独立\s*find/i.test(tagSrc);
  const isReadOnlyFact = /事实包|只读盘点|静态卡/.test(tagSrc);
  if (dmOverride?.isFollowUp && !hasExplicitCodeReview && !/返工|续修|修复审阅|修p[01]|rework|fix\s*p[01]|二改|补改|整改|清零|收敛/.test(clean) && !DEV_TOOL_RE.test(dmTitle) && !isReadOnlyResearch && !isBenchImplementation && !isBlindCodeReview) {
    const firstDm = dispatchTimeline.get(s.sid)?.[0];
    if (firstDm && firstDm !== dmOverride && classifyRole(s, firstDm, ctx) === BENCH_ROLE) return BENCH_ROLE;
  }
  // Real hardware stress execution evidence outranks [action:A2]/[review:none] tags;
  // code blind review, read-only research/diagnosis and bench tooling implementation do not count.
  if (hasPositiveHwExec) return BENCH_ROLE;
  if (isBlindCodeReview) return hasR2 ? 'Worker:R2+复审' : 'Worker:A3初审';
  if (/\baction:a2\b/.test(tagSrc)) {
    if (dmTitle && BENCH_RE.test(dmTitle) && !legacyRework && !DEV_TOOL_RE.test(dmTitle) && !NON_HW_LOCAL_TASK_RE.test(dmTitle) && !/原子部署|同步推送|脚本/.test(dmTitle) && !hasNoHw && !isBlindCodeReview && !isReadOnlyResearch && !isBenchImplementation) return BENCH_ROLE;
    return (isRework || (hasR2 && !isPostApprovalFollowUp)) ? 'Worker:A2返工' : 'Worker:A2编码首轮';
  }
  if (/\baction:a1\b/.test(tagSrc)) return 'Worker:A1调研';
  if (/\baction:a4\b/.test(tagSrc)) {
    if (isReviewNone) return 'Worker:A1调研';
    return hasR2 ? 'Worker:R2+复审' : 'Worker:A4终审';
  }
  if (/\baction:a3\b/.test(tagSrc)) {
    if (isReviewNone) return 'Worker:A1调研';
    return hasR2 ? 'Worker:R2+复审' : 'Worker:A3初审';
  }
  const isFixOrDev = legacyRework || DEV_TOOL_RE.test(clean);
  if (!isFixOrDev && !isReviewNone) {
    if (hasR2 && hasExpRev) return 'Worker:R2+复审';
    if (/\ba4\b|终审|核验|verify|verdict|裁决|主审/.test(clean)) return 'Worker:A4终审';
    if (/\ba3\b|初审|盲审|独立审阅|对抗审阅|代码审查|代码审阅|code review|gap sweep|\breview\b|审阅|审查/.test(clean)) return 'Worker:A3初审';
  }
  const benchSrc = dmTitle || clean;
  if (!isFixOrDev && !hasNoHw && !isBlindCodeReview && !isReadOnlyResearch && !isBenchImplementation && BENCH_RE.test(benchSrc)) return BENCH_ROLE;
  if (/\ba1\b|调研|调查|排查|诊断|勘察|探查|只读|研究|分析|取证|静态卡|事实包/.test(clean) && !/\ba2\b|编码|实现|修复|开发|整改/.test(clean)) return 'Worker:A1调研';
  if (isRework || (hasR2 && !isPostApprovalFollowUp)) return 'Worker:A2返工';
  return 'Worker:A2编码首轮';
}

export const JOURNAL_WAKE_RE = /From:|\[Agent mail|ORCA:|Look around|Orca restarted\.|Orca started|You are working inside Orca|Orca: you were just created|(?:^|\n)Tidy-up:/i;
export function isWorkerDispatchPrompt(text) {
  return /You are working inside Orca|You are a dispatched worker/i.test(String(text || ''));
}
export function classifyJournalUserMessage(body, text = '') {
  const b = body || {};
  if (b.typedBy) return 'human';
  if (b.from || b.automationRun || b.origin === 'automation-run' || JOURNAL_WAKE_RE.test(String(text || ''))) return 'mailWake';
  return 'other';
}

export function computeOver50Cost(callSeq) {
  const arr = Array.isArray(callSeq) ? callSeq.slice() : [];
  arr.sort((a, b) => (Number(a?.t) || 0) - (Number(b?.t) || 0) || (Number(a?.seq) || 0) - (Number(b?.seq) || 0));
  return arr.slice(50).reduce((sum, c) => sum + (Number(c?.cost) || 0), 0);
}

const emptyCoordDim = () => ({ cost: 0, sessions: 0, mailWakes: 0, humanMsgs: 0, over50Cost: 0, over50Sessions: 0 });
const addCoordDim = (dim, s) => {
  dim.cost += s.cost; dim.sessions += 1; dim.mailWakes += s.mailWakes; dim.humanMsgs += s.humanMsgs;
  dim.over50Cost += s.over50Cost; if (s.over50) dim.over50Sessions += 1;
};
const makeCoordDim = (key, label) => ({ key, label, ...emptyCoordDim() });

export function coordLayerKey(session) {
  if (session.role === '协调:定时播报') return 'broadcastBody';
  if (session.role === '协调:周期巡检') return 'automationPatrol';
  return Number(session.humanMsgs) > 0 ? 'ownerDirect' : 'pureBot';
}

export function buildCoordBreakdown(sessionsInput, coordRoleSum = null) {
  const layers = {
    ownerDirect: makeCoordDim('ownerDirect', 'Owner直接参与'),
    pureBot: makeCoordDim('pureBot', '纯Bot无人协调'),
    automationPatrol: makeCoordDim('automationPatrol', 'Automation定时巡检'),
    broadcastBody: makeCoordDim('broadcastBody', '定时播报本体'),
  };
  layers.ownerDirect.mailGe10 = { sessions: 0, cost: 0 };
  layers.automationPatrol.lookAround = makeCoordDim('lookAround', 'Look around');
  layers.automationPatrol.otherPatrol = makeCoordDim('otherPatrol', '其他巡检/验收');
  layers.broadcastBody.dpskMaxRun = makeCoordDim('dpskMaxRun', 'fast-model:max run');
  layers.broadcastBody.humanFollowUp = makeCoordDim('humanFollowUp', '真人追问会话');
  layers.broadcastBody.other = makeCoordDim('other', '其他（无真人非 fast-model:max）');
  const byBotModel = new Map();
  const total = emptyCoordDim();
  for (const raw of sessionsInput || []) {
    const s = {
      cost: Number(raw.cost) || 0,
      role: String(raw.role || ''),
      bot: String(raw.bot || 'other'),
      label: String(raw.label || ''),
      primaryModel: String(raw.primaryModel || 'unknown'),
      primaryModelIsDpskMax: raw.primaryModelIsDpskMax === true,
      humanMsgs: Number(raw.humanMsgs) || 0,
      mailWakes: Number(raw.mailWakes) || 0,
      over50Cost: Number(raw.over50Cost) || 0,
      over50: raw.over50 === true,
    };
    const key = coordLayerKey(s);
    const layer = layers[key];
    addCoordDim(layer, s);
    addCoordDim(total, s);
    if (key === 'ownerDirect') {
      if (s.mailWakes >= 10) { layer.mailGe10.sessions += 1; layer.mailGe10.cost += s.cost; }
    } else if (key === 'pureBot') {
      const gk = `${s.bot}|${s.primaryModel}`;
      let g = byBotModel.get(gk);
      if (!g) { g = { bot: s.bot, primaryModel: s.primaryModel, ...emptyCoordDim() }; byBotModel.set(gk, g); }
      addCoordDim(g, s);
    } else if (key === 'automationPatrol') {
      addCoordDim(/^\s*look\s*around\b/i.test(s.label) ? layers.automationPatrol.lookAround : layers.automationPatrol.otherPatrol, s);
    } else if (key === 'broadcastBody') {
      const sub = s.humanMsgs > 0 ? layers.broadcastBody.humanFollowUp : (s.primaryModelIsDpskMax ? layers.broadcastBody.dpskMaxRun : layers.broadcastBody.other);
      addCoordDim(sub, s);
    }
  }
  layers.pureBot.byBotModel = [...byBotModel.values()].sort((a, b) => b.cost - a.cost || a.bot.localeCompare(b.bot) || a.primaryModel.localeCompare(b.primaryModel));
  const layerSum = [layers.ownerDirect, layers.pureBot, layers.automationPatrol, layers.broadcastBody].reduce((n, x) => n + x.cost, 0);
  const target = coordRoleSum == null ? layerSum : Number(coordRoleSum);
  const delta = Math.abs(layerSum - target);
  return {
    total,
    layers,
    conservation: { layerSum, coordRoleSum: target, delta, displayDelta: `$${delta.toFixed(6)}` },
  };
}

const READ_CAT_KEYS = ['firstRead', 'pagination', 'postEditRecheck', 'preReadGuardReslice', 'preReadGuardBlocked', 'preReadGuardDupBlocked', 'exactSame', 'postCompactDup', 'fullCoveredSubrange', 'overlapOther', 'otherRead', 'errorOrNoResult'];
const normSliceVal = (v) => v == null ? null : typeof v === 'boolean' ? Number(v) : typeof v === 'number' ? (Number.isInteger(v) ? v : String(v)) : String(v);
const zeroCats = () => Object.fromEntries(READ_CAT_KEYS.map((k) => [k, 0]));

export function classifyReadStats(readEvents, readResults, editEvents, editResults) {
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

export function summarizeBenchDecay({
  billingBenchIds = new Set(),
  transcriptBenchIds = new Set(),
  dispatchBenchIds = new Set(),
  sessRowById = new Map(),
  botById = new Map(),
  skillIds = new Set(),
  evidenceById = new Map(),
  pollById = new Map(),
  dispatchesById = new Map(),
  sessionTextFor = null,
} = {}) {
  const idSet = new Set([...billingBenchIds, ...transcriptBenchIds, ...dispatchBenchIds].filter((id) => typeof id === 'string' && id));
  const ids = [...idSet].sort();
  const samples = ids.map((id) => {
    const row = sessRowById.get(id) || null;
    const observed = transcriptBenchIds.has(id);
    const evidence = (evidenceById.get(id) || []).map((e) => ({ ...e }));
    const pb = pollById.get(id) || {};
    const dispatchList = (dispatchesById.get(id) || []).map((d) => ({ ...d }));
    const sid = row?.sid || id;
    const bot = row?.bot || botById.get(id) || 'other';
    const session = sessionTextFor
      ? sessionTextFor(id, row)
      : (row ? `${String(sid).slice(0, 8)}${row.label ? ' ' + String(row.label).slice(0, 34) : ''}` : String(id).slice(0, 8));
    return {
      sid,
      session,
      bot,
      hasBilling: Boolean(row),
      cost: row ? (Number(row.cost) || 0) : 0,
      calls: row ? (Number(row.calls) || 0) : 0,
      observed,
      skillHit: observed && skillIds.has(id),
      evidence,
      skillNames: [...new Set(evidence.map((e) => e.skillName).filter(Boolean))],
      pollCalls: Number(pb.calls) || 0,
      pollCallsAfterSkill: Number(pb.afterSkill) || 0,
      reused: dispatchList.length > 1,
      dispatchCount: dispatchList.length,
      dispatches: dispatchList,
    };
  });
  const total = samples.length;
  const observed = samples.filter((s) => s.observed).length;
  const skill = samples.filter((s) => s.skillHit).length;
  const unknown = total - observed;
  const miss = observed - skill;
  const pollCalls = samples.reduce((n, s) => n + s.pollCalls, 0);
  const pollSessions = samples.filter((s) => s.pollCalls > 0).length;
  const pollCallsAfterSkill = samples.reduce((n, s) => n + s.pollCallsAfterSkill, 0);
  const skillHitRate = total ? skill / total : null;
  const skillHitRateObserved = observed ? skill / observed : null;
  const redSkill = total > 0 && (skillHitRate < 0.5 || unknown > 0);
  const redPoll = pollCalls > 0;
  return {
    benchSessionsTotal: total,
    benchSessionsObserved: observed,
    benchSessionsSkill: skill,
    benchSessionsMiss: miss,
    benchSessionsUnknown: unknown,
    skillHitRate,
    skillHitRateObserved,
    pollCalls,
    pollSessions,
    pollCallsAfterSkill,
    samples,
    redLight: redSkill || redPoll,
    redSkill,
    redPoll,
  };
}
