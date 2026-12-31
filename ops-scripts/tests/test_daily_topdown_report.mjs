import test from 'node:test';
import assert from 'node:assert/strict';
import {
  BENCH_ROLE,
  benchSkillNameFromReadPath,
  classifyReadStats,
  classifyRole,
  isBenchSkillName,
  isFormalBroadcast,
  summarizeBenchDecay,
} from '../daily_topdown_report_lib.mjs';

function makeDispatchCtx(sid, title, spec, extra = {}) {
  const specHead = String(spec || '').split('\n').map((x) => x.trim()).find(Boolean) || '';
  const dm = {
    id: 'ctx_test',
    ts: Date.parse('2026-12-29T10:00:00Z'),
    title,
    specHead,
    specFull: spec,
    creatorSid: '',
    followUpOfId: extra.followUpOfId || '',
    retryOfId: extra.retryOfId || '',
    isFollowUp: Boolean(extra.isFollowUp),
    isRetry: Boolean(extra.isRetry),
  };
  return {
    s: { sid, label: title, bucket: 'item_direct' },
    ctx: {
      homes: new Set(),
      parents: new Map([[sid, 'coordinator']]),
      dispatchMeta: new Map([[sid, { title, specHead, specFull: spec, creatorSid: '', isFollowUp: dm.isFollowUp, isRetry: dm.isRetry, dispatchIds: new Set(['ctx_test']) }]]),
      autoNameById: new Map(),
      autoNameBySid: new Map(),
      lookupRevEntry: () => null,
      revRoleFromEntry: () => '',
      dispatchTimeline: new Map([[sid, [dm]]]),
    },
  };
}

test('isFormalBroadcast accepts date-prefixed/legacy names and keeps dev/child exclusions', () => {
  const base = { parents: new Map(), dispatchMeta: new Map(), automation: new Set() };
  const cases = [
    [{ sid: 'date', name: '2026-12-30 10:01 全队事务播报' }, {}, true],
    [{ sid: 'legacy', name: '10:01 全队事务播报' }, {}, true],
    [{ sid: 'short-hour', name: '2026-12-30 9:05 全队事务播报' }, {}, true],
    [{ sid: 'non-bcast', name: '2026-12-30 10:01 项目日报' }, {}, false],
    [{ sid: 'dev', name: '2026-12-30 10:01 全队事务播报 整改回放' }, {}, false],
    [{ sid: 'child', name: '2026-12-30 10:01 全队事务播报' }, { parents: new Map([['child', 'coordinator']]) }, false],
    [{ sid: 'disp', name: '10:01 全队事务播报' }, { dispatchMeta: new Map([['disp', {}]]) }, false],
    [{ sid: 'auto', name: '定时播报' }, { automation: new Set(['auto']) }, true],
    [{ sid: 'auto-dev', name: '定时播报 测试' }, { automation: new Set(['auto-dev']) }, false],
  ];
  for (const [bm, over, expected] of cases) {
    assert.equal(isFormalBroadcast(bm, { ...base, ...over }), expected, `${bm.sid} ${bm.name}`);
  }
});

test('Read SKILL.md uses direct parent skill name, not ancestor path', () => {
  assert.equal(benchSkillNameFromReadPath('/workspace/shared_skills/cli-tool/SKILL.md'), 'cli-tool');
  assert.equal(isBenchSkillName(benchSkillNameFromReadPath('/workspace/shared_skills/cli-tool/SKILL.md')), false);
  assert.equal(benchSkillNameFromReadPath('/workspace/performance/.claude/skills/cli-tool/SKILL.md'), 'cli-tool');
  assert.equal(isBenchSkillName(benchSkillNameFromReadPath('/workspace/performance/.claude/skills/cli-tool/SKILL.md')), false);
  assert.equal(benchSkillNameFromReadPath('/workspace/skills/jump-remote-session/SKILL.md'), 'jump-remote-session');
  assert.equal(isBenchSkillName('jump-remote-session'), true);
  assert.equal(benchSkillNameFromReadPath('/workspace/performance/.claude/skills/serving-performance/SKILL.md'), 'serving-performance');
  assert.equal(isBenchSkillName('serving-performance'), true);
  assert.equal(isBenchSkillName('cli-tool'), false);
  assert.equal(benchSkillNameFromReadPath('C:\\skills\\jump-remote-session\\SKILL.md'), 'jump-remote-session');
});

test('classifyRole restores normal A2 GPU/ABBA/bench_runner execution', () => {
  const first = makeDispatchCtx(
    's-bench-1',
    '[action:A2][review:none] GPU0 实机压测',
    '在 GPU0 调用 bench_runner 做 ABBA 实机压测并采集性能数据。',
  );
  assert.equal(classifyRole(first.s, null, first.ctx), BENCH_ROLE);

  const antiFake = makeDispatchCtx(
    's-bench-2',
    '[action:A2][review:none] GPU0 实机压测',
    '你是机械执行与数据采集器，在 GPU0 做 ABBA 实机压测。不得以 mock 冒充实机。',
  );
  assert.equal(classifyRole(antiFake.s, null, antiFake.ctx), BENCH_ROLE);

  const taskOrder = makeDispatchCtx(
    's-bench-3',
    '[scope:medium][review:none]',
    '[scope:medium][review:none] 任务：在 L20 GPU7 上执行 4 臂对称 ABBA 实测与彻底清场。',
  );
  assert.equal(classifyRole(taskOrder.s, null, taskOrder.ctx), BENCH_ROLE);

  const envTitleFallback = makeDispatchCtx(
    's-bench-4',
    '[action:A2][review:none] n017 GPU6 单卡隔离容器+remote 沙箱实测',
    '# 任务 Spec：在空闲单卡 L20（n017 GPU6 隔离容器）+ remote 沙箱执行剩余 4 项复验\n阶段 1：n017 GPU6 只读勘察\n2. 只读核查 n017\n在真实 L20 GPU6 隔离环境执行远端协议实测并双端清场。',
  );
  assert.equal(classifyRole(envTitleFallback.s, null, envTitleFallback.ctx), BENCH_ROLE);

  const remoteSandbox = makeDispatchCtx(
    's-bench-5',
    '[action:A2] 远端独立沙箱执行 示例平台 动态 E2E 验收',
    '[tier:T2|action:A2] 在远端独立沙箱执行 scripts/sandbox_e2e.py 三进程动态验收，并做非 root 生产只读观测。',
  );
  assert.equal(classifyRole(remoteSandbox.s, null, remoteSandbox.ctx), BENCH_ROLE);
});

test('classifyRole keeps local CAS/Hook narrow fixes out of bench role and retains real bench', () => {
  const cases = [
    [
      '10f6b085',
      '压测 Skill 路由 L20 误注入窄修与隔离强审',
      '[scope:small][action:A2] 通道 B 二次窄修：刷新横幅邮件分类与火焰图/架构文档误注入\n精确修复2：裸火焰图及纯架构文档误触发，或与nsys/实机压测/GPU强共现。',
      {},
      'Worker:A2编码首轮',
    ],
    [
      '10f6b085-r2',
      '[scope:small][action:A2] 按A4确认2个P1原地整改与回放',
      '[scope:small][action:A2] 通道B二次窄修 R2：仅按A4确认的2个P1原地整改',
      { isFollowUp: true },
      'Worker:A2返工',
    ],
    [
      '5229d642',
      '[scope:small][tier:T2|action:A2|m:fast-model-max] Item 415 CAS 原子上线与零外发真机回归',
      '# [scope:small][tier:T2|action:A2|m:fast-model-max] Item 415 CAS 原子上线 + 重启验活 + 零外发真机回归\n你正在执行 Item 415（orca-chat-bridge 全入口拦截 NO_REPLY）的单出口 CAS 原子上线与真机零外发验收。',
      {},
      'Worker:A2编码首轮',
    ],
    [
      'd567054f',
      '[scope:small][tier:T2|action:A2|m:fast-model-max] Item 408 CAS 原子上线 + 真机惊舟双场景 LLM E...',
      '[scope:small][tier:T2|action:A2|m:fast-model-max]\nItem 408（Planner Item 407）过审 commit CAS 原子上线、清理旧整群映射、重启验活、离线隔离真机惊舟双场景 LLM E2E 与 orca_setups dev 脱敏同步',
      {},
      'Worker:A2编码首轮',
    ],
    [
      '1fc0116c',
      'Item 348 曼哈顿过载保护 DEV包(1.0.9.5196) 4组构造流量实机对照压测 [review:none][tier:T2|action:A...',
      '[review:none][tier:T2|action:A2|m:fast-model-max]\nItem 348（曼哈顿 org-a/torch 持续过载保护 !14177）在空闲 GPU 上完成 4 组构造流量对照实测，优先走 bench_runner.py 单次远端编排。',
      {},
      BENCH_ROLE,
    ],
  ];
  for (const [sid, title, spec, extra, expected] of cases) {
    const c = makeDispatchCtx(`s-${sid}`, title, spec, extra);
    assert.equal(classifyRole(c.s, null, c.ctx), expected, `${sid}: ${title}`);
  }
});

test('classifyRole keeps blind review, tool implementation and no-execution exclusions', () => {
  const blind = makeDispatchCtx(
    's-blind',
    '[review:none][tier:T1|m:demo-med] L0 盲测对照实验',
    'A/B 盲测对照实验：只读离线独立单席盲测审查，素材提到 GPU0 ABBA 实机压测与 bench_runner。',
  );
  assert.equal(classifyRole(blind.s, null, blind.ctx), 'Worker:A3初审');

  const a2Blind = makeDispatchCtx(
    's-a2-blind',
    '[action:A2][review:none] L0 盲测对照实验',
    'A/B 盲测对照实验：只读离线独立单席盲测审查，素材提到 GPU0 ABBA 实机压测。',
  );
  assert.equal(classifyRole(a2Blind.s, null, a2Blind.ctx), 'Worker:A3初审');

  const tooling = makeDispatchCtx(
    's-tooling',
    '[action:A2] 实现 bench_runner 压测 Runner',
    '实现并交付 bench_runner 压测工具；在 GPU0 调用 bench_runner 做 ABBA 实机压测并采集性能数据。',
  );
  assert.equal(classifyRole(tooling.s, null, tooling.ctx), 'Worker:A2编码首轮');

  const toolingBySpec = makeDispatchCtx(
    's-tooling-2',
    '[action:A2] GPU0 压测 Runner',
    '实现并交付 bench_runner 压测工具；在 GPU0 调用 bench_runner 做 ABBA 实机压测并采集性能数据。',
  );
  assert.equal(classifyRole(toolingBySpec.s, null, toolingBySpec.ctx), 'Worker:A2编码首轮');

  const research = makeDispatchCtx(
    's-research',
    '[action:A3][review:design] 只读调研与方案设计',
    '只读源码调研与方案设计，在 GPU0 调用 bench_runner 做 ABBA 实机压测的方案梳理，不执行硬件。',
  );
  assert.equal(classifyRole(research.s, null, research.ctx), 'Worker:A3初审');

  const noExec = makeDispatchCtx(
    's-noexec',
    '[action:A2][review:none] GPU0 实机压测',
    '不运行 GPU 负载，不执行硬件。',
  );
  assert.equal(classifyRole(noExec.s, null, noExec.ctx), 'Worker:A2编码首轮');
});

test('summarizeBenchDecay uses one unified set for samples, rates and polling', () => {
  const out = summarizeBenchDecay({
    billingBenchIds: new Set(['reused']),
    dispatchBenchIds: new Set(['reused', 'dispatch-only']),
    transcriptBenchIds: new Set(['reused', 'transcript-only']),
    sessRowById: new Map([
      ['reused', { sid: 'reused', label: 'Reused session', bot: 'BotA', cost: 12.5, calls: 100 }],
    ]),
    botById: new Map([['transcript-only', 'BotB'], ['dispatch-only', 'BotC']]),
    skillIds: new Set(['reused', 'dispatch-only']),
    evidenceById: new Map([
      ['reused', [{ tool: 'Skill', value: 'jump-remote-session', skillName: 'jump-remote-session', ts: '2026-12-29T10:00:00.000Z' }]],
    ]),
    pollById: new Map([
      ['reused', { calls: 2, afterSkill: 1 }],
      ['transcript-only', { calls: 1, afterSkill: 0 }],
    ]),
    dispatchesById: new Map([
      ['reused', [
        { id: 'd-bench', role: BENCH_ROLE, ts: '2026-12-29T09:00:00.000Z', inWindow: true, title: 'GPU0 ABBA', isFollowUp: false, isRetry: false },
        { id: 'd-code', role: 'Worker:A2编码首轮', ts: '2026-12-29T11:00:00.000Z', inWindow: true, title: 'coding', isFollowUp: true, isRetry: false },
      ]],
    ]),
    sessionTextFor: (id, row) => row ? `${id} ${row.label}` : id,
  });
  assert.equal(out.benchSessionsTotal, 3);
  assert.equal(out.benchSessionsObserved, 2);
  assert.equal(out.benchSessionsUnknown, 1);
  assert.equal(out.benchSessionsSkill, 1);
  assert.equal(out.benchSessionsMiss, 1);
  assert.equal(out.skillHitRate, 1 / 3);
  assert.equal(out.skillHitRateObserved, 1 / 2);
  assert.equal(out.pollCalls, 3);
  assert.equal(out.pollSessions, 2);
  assert.equal(out.pollCallsAfterSkill, 1);
  assert.equal(out.redLight, true);
  assert.equal(out.samples.reduce((n, s) => n + s.pollCalls, 0), out.pollCalls);
  assert.equal(out.samples.filter((s) => s.pollCalls > 0).length, out.pollSessions);
  assert.equal(out.samples.reduce((n, s) => n + s.pollCallsAfterSkill, 0), out.pollCallsAfterSkill);

  const byId = Object.fromEntries(out.samples.map((s) => [s.sid, s]));
  assert.equal(byId.reused.reused, true);
  assert.equal(byId.reused.dispatchCount, 2);
  assert.equal(byId.reused.skillHit, true);
  assert.deepEqual(byId.reused.skillNames, ['jump-remote-session']);
  assert.equal(byId['transcript-only'].observed, true);
  assert.equal(byId['transcript-only'].hasBilling, false);
  assert.equal(byId['transcript-only'].cost, 0);
  assert.equal(byId['dispatch-only'].observed, false);
  assert.equal(byId['dispatch-only'].skillHit, false);
  assert.equal(byId['dispatch-only'].hasBilling, false);
});

test('Item371 read stats preserve re-read, guard and new-window semantics', () => {
  const role = 'Worker:A2编码首轮';
  const reads = [], readResults = new Map(), edits = [], editResults = new Map();
  let seq = 0, ts = 1000;
  const fullMeta = { startLine: 1, numLines: 100, full: true };
  const addRead = (id, p, gen, extra = {}, result = null) => {
    ts += 10;
    reads.push({ id, sessKey: 's1', ts, seq: seq++, path: p, gen, role, rawOffset: null, rawLimit: null, pages: null, ...extra });
    if (result) readResults.set(id, result);
  };
  addRead('r1', '/A', 0, {}, { isError: false, fileMeta: fullMeta });
  ts += 1;
  edits.push({ id: 'e1', sessKey: 's1', ts, seq: seq++, path: '/A' });
  editResults.set('e1', { success: true, ts });
  addRead('r2', '/A', 0, {}, { isError: false, fileMeta: fullMeta });
  addRead('r3', '/A', 0, { rawOffset: 101, rawLimit: 100 }, { isError: false });
  addRead('r4', '/A', 0, { rawOffset: 1, rawLimit: 50 }, { isError: false });
  addRead('r5', '/A', 0, { rawOffset: 1, rawLimit: 50 }, { isError: false });
  addRead('r6', '/A', 0, { rawOffset: 50, rawLimit: 100 }, { isError: false });
  addRead('r7', '/B', 0, {}, { isError: false, fileMeta: fullMeta });
  addRead('r8', '/B', 1, { rawOffset: 1, rawLimit: 50 }, { isError: false });
  addRead('r9', '/B', 1, { rawOffset: 1, rawLimit: 20 }, { isError: false });
  addRead('r10', '/B', 1, { rawOffset: 1, rawLimit: 50 }, { isError: false });
  addRead('g1', '/C', 0, { rawOffset: 1, rawLimit: 3000 }, { isError: true, preGuard: 'slice' });
  addRead('g2', '/C', 0, { rawOffset: 1, rawLimit: 2000 }, { isError: false });
  addRead('g3', '/C', 0, { rawOffset: 1, rawLimit: 2000 }, { isError: false });
  addRead('d1', '/D', 0, { rawOffset: 1, rawLimit: 10 }, { isError: true, preGuard: 'dup' });
  addRead('m1', '/E', 0);
  const out = classifyReadStats(reads, readResults, edits, editResults);
  assert.equal(out.totalReads, 15);
  assert.deepEqual(out.categories, {
    firstRead: 2, pagination: 1, postEditRecheck: 1, preReadGuardReslice: 1,
    preReadGuardBlocked: 1, preReadGuardDupBlocked: 1, exactSame: 3, postCompactDup: 1,
    fullCoveredSubrange: 1, overlapOther: 2, otherRead: 0, errorOrNoResult: 1,
  });
  assert.deepEqual(out.normalBehavior, { pagination: 1, postEditRecheck: 1, preReadGuardSlicing: 2 });
  assert.deepEqual(out.badReread, { postCompactDup: 1, exactSame: 3, total: 4, rate: 4 / 15 });
  assert.equal(out.byRole[role].total, 15);
  assert.deepEqual(out.byRole[role].categories, out.categories);
});
