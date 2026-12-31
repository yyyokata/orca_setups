import test from 'node:test';
import assert from 'node:assert/strict';
import {
  BENCH_ROLE,
  benchSkillNameFromReadPath,
  buildCoordBreakdown,
  classifyJournalUserMessage,
  classifyReadStats,
  classifyRole,
  computeOver50Cost,
  coordLayerKey,
  isBenchSkillName,
  isFormalBroadcast,
  isProjectWorkspace,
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

test('classifyRole strips post-approval delivery pseudo-rework from A2', () => {
  const cases = [
    [
      'strong-review-cleared-push-original-draft',
      '强审清零：推原Draft分支并核验同SHA实跑产物',
      '[scope:small][action:A2] R2独立A4已清零：verdict.json，p0=0,p1=0,blocking=false。进入授权交付段，不再改代码或为P2/P3返审。固定已过审HEAD cc171d212902841e3955593c7cb2e0a3a6879216，先确认工作区/远端仍符合预期。',
      { isFollowUp: true },
    ],
    [
      'stage1-strong-review-cleared-exact-lease-push',
      '[scope:medium] Stage1 强审清零：精确 lease 推 17e07 并闭环原生 CI，Stage2 仍待审',
      'Stage1 d652f5588ab4981c82fbaf291b207fe7738cf18e..17e07ff0ed452471c0fe8658cf7ad9a58d47eed2 独立审查 verdict 位于 /opt/agent/.orca/chat-scratch/dcb26a084fb1e278d06bd345a9fc98c7/review-stage1-17e07-r1/verdict.json，p0=0、p1=0、blocking=false。现明确放行仅 Stage1 既有分支：确认可恢复备份后精确 lease 推送并闭环原生 CI。',
      { isFollowUp: true },
    ],
    [
      'r4-approved-exact-lease-push-new-sha-relink-ci-with-hasR2',
      '[scope:medium][action:A2] R4过审：精确lease推新SHA并重挂CI',
      '特批 R4 独立复审通过（overload-r193-review-native-gate-r4/verdict.json），0P0/0P1/blocking=false，批准唯一新HEAD6332dfd46cc9614075f7db8fd0a1764061cfb444。执行获授权交付段：精确lease推新SHA并重挂原生CI。',
      { isFollowUp: true },
    ],
    [
      'issue25-cleared-push-branch-draft-mr-ci',
      'Issue #25 P1：强审清零后推个人分支建 Draft MR 并挂原生 CI 观察',
      '[scope:small][action:A2] Issue #25 P1：R2 独立强审清零，续原 Worker 打包交付推分支 + Draft MR + 原生 CI 0-Token 观察。执行事项 409，Planner主事项 316。工作区 project-a-issue25-p1-ci；个人分支 NaN/feat/sandbox-e2e-ci；获审 HEAD 固定。',
      { isFollowUp: true },
    ],
    [
      'independent-review-cleared-exact-push-ci-delivery',
      '[scope:small][action:A2] 独立审查清零后精确推送与同 SHA CI 交付',
      '已实读独立frontier-model-high主报告及verdict.json，固定6adad3ff22bbf10fc1b84f2e77fde906361d024a，P0=0/P1=0/blocking=false。本轮不再续审、不改码。执行交付段：保存备份并精确推送同 SHA 原生 CI 交付。',
      { isFollowUp: true },
    ],
    [
      'issue35-approved-push-draft-mr-ci-delivery',
      'Issue 35 过审后推送 Draft MR 与原生 CI 交付',
      '[scope:small][action:A2] Issue 35 过审后推送 Draft MR 并完成原生 CI 交付，保持 Draft 不转 Ready。',
      { isFollowUp: true },
    ],
    [
      'q2-review-passed-push-original-draft',
      'Q2复核通过：推原Draft并完成新SHA平台实核',
      'Q2 复核通过，全部 P1 清零。推原 Draft 并完成新 SHA 平台实核。',
      { isFollowUp: true },
    ],
    [
      'pure-format-authorized-direct-push-ci',
      '[scope:medium][action:A2] 纯格式已授权直接推送并重挂原生CI',
      'Planner明确授权：纯clang-format机械提交，免第5轮独立审查，直接推个人分支更新既有Draft/触发新SHA原生CI/重挂ci_watch。',
      { isFollowUp: true },
    ],
    [
      'item420-desensitized-sync-and-push',
      'Item 420 续跑：接入 sync.config.local.json transform 脱敏同步并推 orca_setups dev',
      '选方案 (a) 复用既有脱敏同步流水线（不改任何已过审生产/测试源码）：新增条目后脱敏同步并推 orca_setups dev。',
      { isFollowUp: true },
    ],
    [
      'post-approval-retry-not-rework',
      '强审清零：推原Draft分支并核验同SHA实跑产物',
      '[scope:small][action:A2] R2独立A4已清零，进入授权交付段，固定已过审HEAD，推原Draft并核验同SHA实跑产物。',
      { isRetry: true },
    ],
    [
      'ctx_809ca0fa755c-strong-review-passed-push',
      '[scope:medium][action:A2] 强审通过：推送两单固定SHA并登记原生CI',
      '[scope:medium][action:A2] 进入已授权交付段，不增加新的修改。独立强审通过：p0=0,p1=0,blocking=false。',
      { isFollowUp: true },
    ],
    [
      'ctx_d07ae5275ed8-cas-hotfix-dev-incremental-push',
      'Item 374 Phase 1 G3 SQLite 热修：仅 cron CAS 更新 + orca_setups dev 增量推送',
      '# [action:A2][release] Item 374 Phase 1 G3 SQLite 热修仅 cron CAS 更新 + orca_setups origin/dev 推送',
      { isFollowUp: true },
    ],
    [
      'ctx_d5c43419dad1-pkg1-readonly-delivery',
      '[scope:medium][action:A2] Pkg1截止核验与真实下载交割',
      '只读核验 Pkg1 截止状态并完成真实下载交割，不写代码。',
      { isFollowUp: true },
    ],
    [
      'ctx_4ec1a5268fd2-pkg2-readonly-delivery',
      '[scope:medium][action:A2] Pkg2截止核验与真实下载交割',
      '只读核验 Pkg2 截止状态并完成真实下载交割，不写代码。',
      { isFollowUp: true },
    ],
    [
      'ctx_a7aed414e414-double-branch-readonly-delivery',
      '[scope:small] [action:A2] 双分支当前SHA终态只读交割',
      '双分支当前 SHA 终态只读交割，不修改代码。',
      { isFollowUp: true },
    ],
    [
      'ctx_3c69f07e80cc-pkg3-readonly-delivery',
      '[scope:medium][action:A2] 09:00新Pkg3成功后的真实下载交割',
      '新 Pkg3 成功后的真实下载交割，只读核验。',
      { isFollowUp: true },
    ],
    [
      'ctx_21c606b12af3-double-pilot-readonly-delivery',
      '[scope:small] 双 Pilot 终态齐备只读最终交割',
      '# [scope:small] [action:A2] Pilot 双分支真实 CI 终态只读最终交割',
      { isFollowUp: true },
    ],
    [
      'ctx_396f20ccdb3b-frozen-packages-recoverable-delivery',
      '[review:none][action:A2] 方案A已定：冻结8eeb三包并准备可恢复清理交割',
      '冻结 8eeb 三包并准备可恢复清理交割。',
      { isFollowUp: true },
    ],
    [
      'ctx_ba55f0b6e957-mst-ci-notice-final-delivery',
      '[review:none] MST 最后 CI 通知已到：单次终态与线程最终交割',
      '[scope:small][action:A2] MST 最后 CI 通知已到，完成单次终态与线程最终交割。',
      { isFollowUp: true },
    ],
    [
      'ctx_eaa5f349f6d2-ci-green-readonly-delivery',
      'Issue #25 P1：CI 全绿后只读终验日志并交割，保持 Draft',
      '[scope:small][action:A2] CI 全绿后只读终验日志并交割，保持 Draft，不写代码、不推新 SHA。',
      { isFollowUp: true },
    ],
    [
      'ctx_05926f548697-ci-green-readonly-final-delivery',
      '[scope:small][action:A2] CI终态已绿 只读最终交割核验',
      '请单轮仅只读最终交割核验，不代码修改。',
      { isFollowUp: true },
    ],
    [
      'ctx_bb1ccac1bd28-operational-delivery-followup',
      '继续完成 Item 391 剩余 Step3-5（dev 补测推送 + crontab 2h + 线上 dry-run 核验）',
      '并发会话已完成脚本修复并推至 origin/dev；请接续完成剩余 Step3-5 的 dev 推送、crontab 与线上 dry-run 核验。',
      { isFollowUp: true },
    ],
    [
      'delivery-title-ignores-spec-template-pollution',
      '[scope:small][action:A2] Pkg1截止核验与真实下载交割',
      '历史模板：曾返工修复失败，未推送；本单仅只读交割。',
      { isFollowUp: true },
    ],
  ];
  for (const [name, title, spec, extra] of cases) {
    const c = makeDispatchCtx(`s-${name}`, title, spec, extra);
    assert.equal(classifyRole(c.s, null, c.ctx), 'Worker:A2编码首轮', `${name}: ${title}`);
  }
});

test('classifyRole treats first-round A2 as normal coding unless explicit rework words', () => {
  const normalCases = [
    [
      'readability-grouping-rectification',
      '定时播报可读性：聚合表格、去噪保底与归类整改',
      '# [scope:medium][action:A2] 定时播报可读性整改：隔离编码与验收\n来源Utility msg_713a63b634fb，承接PlannerItem367及UtilityItem378/385。Lead执行事项386。本轮是新的限定整改，旧播报实现/审查供历史参考，不能覆盖别的活跃worktree。',
    ],
    [
      'workspace-cleanup-convergence',
      '[scope:medium][action:A2] 工作区清理无损收敛与真实烟测',
      '[scope:medium][action:A2] 左侧栏工作区清理规则治本：重复顶层 Repo 隐藏、TTL 收紧、无损移除\n交付给Lead，在新建 orca_setups dev 隔离 worktree 内单轮完成编码、精简测试和 commit。',
    ],
    [
      'a1-prompt-convergence',
      '[scope:small] A1 提示词收敛：隔离实现、真实大包 A/B 与强审交割',
      '# [scope:small][action:A2] Item436/437 A1 提示词收敛、隔离实现与真实大包 A/B\n你负责一轮内完成最小编码、既有测试补最小断言、真实离线 A/B、提交及提起独立强审，不能自审放行。',
    ],
    [
      'project-a-ci-m1-implementation-delivery',
      'project-a 原生 CI 审查机制 M1 实现与 Draft 交割',
      '[scope:small][action:A2][tier:T2|m:fast-model-max] 接续 project-a Draft MR !144 定向精简与切片缺陷修复。你是原作者因六次压缩主动强收敛交割后的全新编码 Worker。你继续负责 Issue #38 和原分支 NaN/feat/ci-review-m1 / Draft MR !144 直至交割。',
    ],
    [
      'rectify-a-part1-cas-atomic-deploy',
      '[scope:small][action:A2] Item 329 整改A Part1：CAS 原子上线 cron_daily_stage1 & cron_canary_gate',
      '[scope:small][action:A2] 整改A Part 1（Item 329 + Cron 发信修复）：仅 CAS 原子上线 cron_daily_stage1.py & cron_canary_gate.py + 线上烟测 + 同步 orca_setups dev\n只部署以下 2 个文件（均来自Lead过审 HEAD 222616025eb4530b9ee3922504a8a81ea3cf7a17）。',
    ],
    [
      'rectify-a-part2-cas-atomic-coinstall',
      '[scope:small][action:A2] 整改A Part2：CAS 原子同装 daily_topdown_report + lib + 线上烟测',
      '[scope:small][action:A2] 整改A Part 2：CAS 原子同装 daily_topdown_report.mjs + daily_topdown_report_lib.mjs + 线上端到端烟测 + 同步 orca_setups dev',
    ],
    [
      'rectify-b-part1-cas-atomic-deploy',
      '[scope:small][action:A2] 整改B Part1（Item322+296）：CAS 原子上线 pre_bash_guard + 隔离烟测',
      '[scope:small][action:A2] 整改B Part 1（Item 322 + Item 296 manual_poll）：仅 CAS 原子上线 pre_bash_guard.py + 线上隔离烟测 + 同步 orca_setups dev',
    ],
    [
      'rectify-b-part2-cas-atomic-deploy',
      '[scope:small][action:A2] 整改B Part2（Item296+366）：CAS 原子上线 post_compact_pointer + 隔离烟测',
      '[scope:small][action:A2] 整改B Part 2（Item 296 + Item 366 保全）：仅 CAS 原子上线 post_compact_pointer.py + 隔离烟测 + 同步 orca_setups dev',
    ],
    [
      'generic-fill-and-clear-first-round',
      '[scope:small][action:A2] 证据补齐与门禁清零',
      '补齐遗漏证据并清零门禁告警，完成交付。',
    ],
  ];
  for (const [name, title, spec] of normalCases) {
    const c = makeDispatchCtx(`s-${name}`, title, spec);
    assert.equal(classifyRole(c.s, null, c.ctx), 'Worker:A2编码首轮', `${name}: ${title}`);
  }

  const explicitReworkCases = [
    ['explicit-rework', '[scope:small][action:A2] 返工：按审阅意见修复唯一P1', '返工处理审阅意见。'],
    ['explicit-continue-repair', '[scope:small][action:A2] 续修：处理剩余P1', '续修剩余P1并回归。'],
    ['explicit-review-fix', '[scope:small][action:A2] 修复审阅：核销P1', '修复审阅遗留问题。'],
    ['explicit-xu-p0', '[scope:small][action:A2] 修 P0 空指针回归', '修 P0 问题。'],
    ['explicit-english-rework', '[scope:small][action:A2] Rework P0 thread regression', 'Rework the P0 review thread.'],
    ['explicit-english-fix-p1', '[scope:small][action:A2] fix P1 in parser', 'fix P1 defect.'],
    ['explicit-second-edit', '[scope:small][action:A2] 二改处理', '二改收敛。'],
    ['explicit-supplement-edit', '[scope:small][action:A2] 补改细节核对', '补改细节。'],
    ['explicit-a4-verdict-first-round', '[scope:small][action:A2] 按A4裁决修复剩余P1', '按A4裁决修复并回归。'],
    ['r4-hasR2-without-approval-delivery', '[scope:medium][action:A2] R4复审：按A4终裁整改2项P1', 'R4复审后按A4终裁整改。'],
  ];
  for (const [name, title, spec] of explicitReworkCases) {
    const c = makeDispatchCtx(`s-${name}`, title, spec);
    assert.equal(classifyRole(c.s, null, c.ctx), 'Worker:A2返工', `${name}: ${title}`);
  }
});

test('classifyRole preserves real A2 rework, follow-ups and retries', () => {
  const cases = [
    [
      'r2-a4-verdict-rectify-6-p1',
      '[scope:medium][action:A2] R2按A4终裁整改6项P1，禁止P2/P3续修',
      'R1 A4终裁 verdict.json：0P0/6introduced P1，blocking=true。复用同一隔离仓与上下文，当前HEAD 90473bd0357f0584c8e6373ef449918ccfca9e6a。请先读完整裁决，严格只修6项P1。',
      { isFollowUp: true },
    ],
    [
      'item366-a4-verdict-fix-unique-p1',
      '[scope:small][action:A2] Item 366 按A4裁决修复唯一P1与原地回归',
      '[scope:small][action:A2] 按A4裁决原地修复唯一P1并回归。',
      { isFollowUp: true },
    ],
    [
      'reject-bloat-slim-down',
      '[scope:small][action:A2] 提审门禁REJECT_BLOAT：按原极简Spec重收口',
      '同HEAD端到端烟测已通过，但review_launch.py首审硬门禁REJECT_BLOAT未启动审查。按原Spec极简复用现有底座、零新增脚本退回原地重收口。',
      { isFollowUp: true },
    ],
    [
      'precommit-failure-diagnose-fix',
      '[scope:medium][action:A2] 原生Pre-commit失败：精准日志核因与处置',
      'ci_watch报告MR14177的一项必过失败：[Pipeline] Pre-commit Check。继续原作者，先原生取该check失败日志核因并处置。',
      { isFollowUp: true },
    ],
    [
      'immediate-template-failure-fix',
      '[scope:small][action:A2] 立即排查并修复同 SHA 模板原生失败',
      'ci_watch终态通知：固定6adad3ff的Required MR template fields失败。立即原生查check失败日志，核精确MR SHA及最新描述snapshot并修复。',
      { isFollowUp: true },
    ],
    [
      'approved-word-but-explicit-rework-excluded',
      '强审清零后推送Draft并排查并修复模板CI失败',
      '强审清零后推送 Draft，但模板 CI 失败需排查并修复模板问题。',
      { isFollowUp: true },
    ],
    [
      'post-approval-word-with-explicit-rework-word',
      '强审清零：推原Draft，返工修复审阅P1',
      '强审清零后推原Draft，同时返工修复审阅P1。',
      { isFollowUp: true },
    ],
    [
      'post-approval-word-with-fix-p1',
      'R4过审：精确lease推新SHA并重挂CI，修P1后交付',
      'R4过审后精确lease推新SHA并重挂CI，修P1后交付。',
      { isFollowUp: true },
    ],
    [
      'post-approval-word-with-rework',
      '独立审查清零后推送Draft，rework修复',
      '独立审查清零后推送Draft，rework修复后交付。',
      { isFollowUp: true },
    ],
    [
      'm1-last-round-rectify',
      'M1 最后一轮整改：收敛词法作用域与明确引用消费',
      '继续Item431，只修a4-verification.md确认的剩余P1，不修5项P2，不自审、不推送。按强审既定最小方向收敛。',
      { isFollowUp: true },
    ],
    [
      'fix-a4-confirmed-probe-p1',
      '修复A4确认的唯一事件探针P1',
      '[scope:small][action:A2] A4已确认本轮唯一P1。仅修ci_review.yaml事件值准入：恢复允许输出值的完整变量名封闭白名单。',
      { isFollowUp: true },
    ],
    [
      'issue25-fix-two-p1-in-place',
      'Issue #25 P1：按已核准 Spec 原地修两项 P1 并实测回收',
      '[scope:small][action:A2] Issue #25 P1：Planner已核准最小 Spec 修订，续原 Worker 原地整改 R1 两项 CONFIRMED/P1，再交Lead增量强审；本轮仍不 push、不建 MR。',
      { isFollowUp: true },
    ],
    [
      'retry-real-rework',
      '[scope:small][action:A2] 按A4终裁整改6项P1并原地回归',
      'R2终裁整改6项P1并原地回归。',
      { isRetry: true },
    ],
    [
      'ctx_c81174213ade-precommit-failure-check-format-closure',
      '[scope:medium][action:A2] aac4 Pre-commit失败定点核查与纯格式收尾',
      '[scope:medium][action:A2] aac4 Pre-commit终态失败定点核查与纯格式收尾',
      { isFollowUp: true },
    ],
    [
      'ctx_95fa1fdb7983-withdraw-out-of-scope-doc-change-before-review',
      '[scope:small][action:A2] 提审前仅撤回超范围文档改动',
      '仅撤回这 3 行文档改动并 amend 本地未推送候选，不扩修。',
      { isFollowUp: true },
    ],
    [
      'ctx_2fe0ab9e51da-test-fix-no-push-before-review',
      '[scope:small][action:A2] Nodus既有测试修复窄取：独立审查前不推送',
      '只修测试文件；独立审查前不推送。',
      { isFollowUp: true },
    ],
    [
      'negative-no-push-only-readonly-followup',
      '[scope:small][action:A2] 只读核查，独立审查前不推送',
      '[scope:small][action:A2] 不推送、不部署，仅只读核查。',
      { isFollowUp: true },
    ],
    [
      'negative-not-yet-pushed-readonly-followup',
      '[scope:small][action:A2] 独立审查前未推送，仅只读核查',
      '[scope:small][action:A2] 尚未推送，仅只读核查。',
      { isFollowUp: true },
    ],
    [
      'negative-forbid-push-with-strong-review-word',
      '强审通过：严禁推送，仅只读核验',
      '[scope:small][action:A2] 强审通过，但本轮严禁推送，仅只读核验。',
      { isFollowUp: true },
    ],
    [
      'negative-no-push-with-strong-review-word',
      '强审通过：仅只读核验，不推送',
      '[scope:small][action:A2] 强审通过，但本轮不推送，仅只读核验。',
      { isFollowUp: true },
    ],
    [
      'strong-review-passed-failure-check-still-rework',
      '强审通过后推送失败定点核查',
      '[scope:small][action:A2] 推送后 CI 失败，需定点核查与处置。',
      { isFollowUp: true },
    ],
    [
      'strong-review-passed-explicit-repair-still-rework',
      '强审通过后推送并修复回归',
      '[scope:small][action:A2] 推送后修复回归缺陷。',
      { isFollowUp: true },
    ],
  ];
  for (const [name, title, spec, extra] of cases) {
    const c = makeDispatchCtx(`s-${name}`, title, spec, extra);
    assert.equal(classifyRole(c.s, null, c.ctx), 'Worker:A2返工', `${name}: ${title}`);
  }
});

function makeUnboundCtx(extra = {}) {
  return {
    homes: new Set(), parents: new Map(), dispatchMeta: new Map(), automation: new Set(),
    autoNameById: new Map(), autoNameBySid: new Map(), lookupRevEntry: () => null, revRoleFromEntry: () => '',
    dispatchTimeline: new Map(), ...extra,
  };
}

test('Item454 unbound action/round fallback preserves Home/Automation/FK priority', () => {
  const worker = { hasWorkerDispatch: true, humanMsgs: 0 };
  const cases = [
    ['a1', { label: '[action:A1] 调研', ...worker }, {}, 'Worker:A1调研'],
    ['a2', { label: '[scope:small][action:A2] 编码', ...worker }, {}, 'Worker:A2编码首轮'],
    ['a2-pipe', { label: '[scope:small][tier:T2|action:A2|m:fast-model-max] 编码', bot: 'Lead', workspace: '/opt/agent/.orca/bots/bot-3', primaryModel: 'frontier-model', ...worker }, {}, 'Worker:A2编码首轮'],
    ['a2-round', { label: '[action:A2][round:R2] 编码', ...worker }, {}, 'Worker:A2编码首轮'],
    ['a3-r1', { label: '[review:L2][action:A3][round:R1] 初审', ...worker }, {}, 'Worker:A3初审'],
    ['a3-no-round', { label: '[review:L2][action:A3] 初审', ...worker }, {}, 'Worker:A3初审'],
    ['a4-r1', { label: '[review:L2][action:A4][round:R1] 终审', ...worker }, {}, 'Worker:A4终审'],
    ['a4-no-round', { label: '[review:L3][action:A4] 终审', ...worker }, {}, 'Worker:A4终审'],
    ['a3-r2', { label: '[review:L2][action:A3][round:R2] 复审', ...worker }, {}, 'Worker:R2+复审'],
    ['a4-r3', { label: '[review:L2][action:A4][round:R3] 复审', ...worker }, {}, 'Worker:R2+复审'],
    ['a4-r2plus', { label: '[review:L2][action:A4][round:R2+] 复审', ...worker }, {}, 'Worker:R2+复审'],
    ['a5-not-a1-a4', { label: '[tier:T0|action:A5|m:fast-model-max] 验收', ...worker }, {}, '协调:独立专项'],
    ['scope-only', { label: '[scope:small] 每日复盘', ...worker }, {}, '协调:独立专项'],
    ['coord-handoff-action-no-dispatch', { label: 'Planner: [scope:medium][action:A2] 项目讨论', bot: 'Lead', workspace: '/opt/agent/.orca/bots/bot-3', primaryModel: 'frontier-model', hasWorkerDispatch: false, humanMsgs: 0 }, {}, '协调:独立专项'],
    ['human-action-with-dispatch', { label: '[action:A2] 项目讨论', bot: 'Lead', ...worker, humanMsgs: 1 }, {}, '协调:独立专项'],
    ['human-action-no-dispatch', { label: '[action:A2] 项目讨论', hasWorkerDispatch: false, humanMsgs: 1 }, {}, '协调:独立专项'],
    ['window-prompt-not-identity', { label: '[action:A2] 编码', hasWorkerDispatch: false, workerPromptMsgs: 3, humanMsgs: 0 }, {}, '协调:独立专项'],
    ['cross-day-action-identity', { label: '[scope:medium][action:A2] 编码', bot: 'Utility', workspace: '/opt/agent/.orca/bots/bot-4', primaryModel: 'reasoning-model', hasWorkerDispatch: true, workerPromptMsgs: 0, humanMsgs: 0 }, {}, 'Worker:A2编码首轮'],
    ['home-priority', { sid: 'home1', label: '[action:A2] 编码', ...worker }, { homes: new Set(['home1']) }, '协调:Home'],
    ['auto-bucket-priority', { sid: 'auto1', label: '[action:A2] 巡检任务', bucket: 'automation_ops', ...worker }, {}, '协调:周期巡检'],
    ['auto-set-excluded', { sid: 'auto2', label: '[action:A2] 编码', ...worker }, { automation: new Set(['auto2']) }, '协调:独立专项'],
  ];
  for (const [name, s0, ctxExtra, expected] of cases) {
    const sid = s0.sid || name;
    assert.equal(classifyRole({ sid, bucket: 'adhoc_or_unknown', ...s0 }, null, makeUnboundCtx(ctxExtra)), expected, name);
  }
  const bound = makeDispatchCtx(
    'bound-bench',
    '[action:A2] GPU0 实机压测',
    '在 GPU0 调用 bench_runner 做 ABBA 实机压测并采集性能数据。',
  );
  assert.equal(classifyRole(bound.s, null, bound.ctx), BENCH_ROLE);
});

test('Item454 unbound no-tag fast-model Worker boundary protects human chats and bot dirs', () => {
  const base = {
    label: '修复构建脚本', bucket: 'adhoc_or_unknown', bot: 'other',
    workspace: '/work/project/foo', primaryModel: 'fast-model',
    humanMsgs: 0, hasWorkerDispatch: true, workerPromptMsgs: 0, multiTurn: true,
  };
  const cases = [
    ['valid-deepseek', {}, 'Worker:A2编码首轮'],
    ['valid-fast-model-max', { primaryModel: 'provider-secondary/fast-model:max', workspace: 'uuid::/work/project/bar' }, 'Worker:A2编码首轮'],
    ['human-other', { humanMsgs: 1 }, '协调:独立专项'],
    ['human-other-with-prompts', { humanMsgs: 2, workerPromptMsgs: 3 }, '协调:独立专项'],
    ['no-worker-dispatch-identity', { hasWorkerDispatch: false }, '协调:独立专项'],
    ['window-prompt-not-identity', { hasWorkerDispatch: false, workerPromptMsgs: 3 }, '协调:独立专项'],
    ['non-other-bot', { bot: 'Planner' }, '协调:独立专项'],
    ['bot-workspace', { workspace: '/opt/agent/.orca/bots/bot-4' }, '协调:独立专项'],
    ['bot-workspace-id', { workspace: 'uuid::/opt/agent/.orca/bots/bot-4/work' }, '协调:独立专项'],
    ['empty-workspace', { workspace: '' }, '协调:独立专项'],
    ['non-fast-model-model', { primaryModel: 'frontier-model' }, '协调:独立专项'],
    ['single-call', { multiTurn: false }, '协调:独立专项'],
    ['scope-only-allowed', { label: '[scope:small] 修复构建脚本' }, 'Worker:A2编码首轮'],
    ['explicit-review-tag-blocks-no-tag', { label: '[review:L2] 修复构建脚本' }, '协调:独立专项'],
    ['explicit-tag-wins', { label: '[review:L2][action:A4][round:R1] 终审' }, 'Worker:A4终审'],
  ];
  for (const [name, over, expected] of cases) {
    assert.equal(classifyRole({ sid: name, ...base, ...over }, null, makeUnboundCtx()), expected, name);
  }
  assert.equal(isProjectWorkspace('/work/proj'), true);
  assert.equal(isProjectWorkspace('uuid::/work/proj'), true);
  assert.equal(isProjectWorkspace('/opt/agent/.orca/bots/bot-4'), false);
  assert.equal(isProjectWorkspace(''), false);
});

test('Item454 journal wake classification and 50/51-round tail boundary', () => {
  const cases = [
    ['human-typedby', { typedBy: { kind: 'human' } }, 'From: ORCA: Look around', 'human'],
    ['agent-mail', { from: { kind: 'agent' } }, 'From: ORCA_SESSION_ID:x', 'mailWake'],
    ['agent-mail-tag', {}, '[Agent mail] status', 'mailWake'],
    ['orca-prefix', {}, 'ORCA: run status', 'mailWake'],
    ['look-around', {}, 'Look around', 'mailWake'],
    ['restarted', {}, 'Orca restarted. resume', 'mailWake'],
    ['automation-run', { automationRun: true }, 'scheduled task', 'mailWake'],
    ['origin-auto', { origin: 'automation-run' }, 'scheduled task', 'mailWake'],
    ['worker-prompt', {}, 'You are working inside Orca, a multi-agent IDE. You are a dispatched worker.', 'mailWake'],
    ['unknown', {}, 'plain note', 'other'],
  ];
  for (const [name, body, text, expected] of cases) {
    assert.equal(classifyJournalUserMessage(body, text), expected, name);
  }
  const calls = (n) => Array.from({ length: n }, (_, i) => ({ t: 1000 + i, seq: i, cost: i === 50 ? 7 : 1 }));
  assert.equal(computeOver50Cost(calls(50)), 0);
  assert.equal(computeOver50Cost(calls(51)), 7);
  assert.equal(computeOver50Cost(calls(52).reverse()), 8);
  assert.equal(computeOver50Cost([]), 0);
});

test('Item454 coordBreakdown four layers are exclusive, exhaustive and conserved', () => {
  const sessions = [
    { role: '协调:独立专项', cost: 10, bot: 'Planner', label: 'owner a', primaryModel: 'reasoning-model:high', humanMsgs: 3, mailWakes: 12, over50Cost: 4, over50: true },
    { role: '协调:独立专项', cost: 5, bot: 'Planner', label: 'owner b', primaryModel: 'reasoning-model:high', humanMsgs: 1, mailWakes: 9, over50Cost: 0, over50: false },
    { role: '协调:Home', cost: 2, bot: 'Lead', label: 'Home', primaryModel: 'frontier-model:high', humanMsgs: 0, mailWakes: 5, over50Cost: 0, over50: false },
    { role: '协调:独立专项', cost: 3, bot: 'Lead', label: 'bot same group', primaryModel: 'frontier-model:high', humanMsgs: 0, mailWakes: 4, over50Cost: 0.5, over50: true },
    { role: '协调:独立专项', cost: 1, bot: 'Lead', label: 'bot same group 2', primaryModel: 'frontier-model:high', humanMsgs: 0, mailWakes: 2, over50Cost: 0, over50: false },
    { role: '协调:周期巡检', cost: 0, bot: 'Utility', label: 'Look around', primaryModel: 'fast-model:max', humanMsgs: 0, mailWakes: 1, over50Cost: 0, over50: false },
    { role: '协调:周期巡检', cost: 4, bot: 'Utility', label: 'Item 1 验收', primaryModel: 'fast-model:max', humanMsgs: 2, mailWakes: 3, over50Cost: 0.2, over50: true },
    { role: '协调:定时播报', cost: 0.5, bot: 'Planner', label: '定时播报 run', primaryModel: 'fast-model:max', primaryModelIsDpskMax: true, humanMsgs: 0, mailWakes: 2, over50Cost: 0, over50: false },
    { role: '协调:定时播报', cost: 6, bot: 'Planner', label: '定时播报 追问', primaryModel: 'reasoning-model:high', primaryModelIsDpskMax: true, humanMsgs: 4, mailWakes: 5, over50Cost: 1, over50: false },
    { role: '协调:定时播报', cost: 2, bot: 'Planner', label: '定时播报 其他', primaryModel: 'reasoning-model:high', primaryModelIsDpskMax: false, humanMsgs: 0, mailWakes: 1, over50Cost: 0, over50: false },
  ];
  const sum = sessions.reduce((s, x) => s + x.cost, 0);
  const out = buildCoordBreakdown(sessions, sum);
  const layers = out.layers;
  const keys = Object.keys(layers);
  assert.deepEqual(keys, ['ownerDirect', 'pureBot', 'automationPatrol', 'broadcastBody']);
  for (const s of sessions) assert.ok(keys.includes(coordLayerKey(s)));
  for (const f of ['sessions', 'cost', 'mailWakes', 'humanMsgs', 'over50Cost', 'over50Sessions']) {
    assert.equal(layers.ownerDirect[f] + layers.pureBot[f] + layers.automationPatrol[f] + layers.broadcastBody[f], out.total[f], f);
  }
  assert.equal(out.total.sessions, sessions.length);
  assert.equal(out.total.cost, sum);
  assert.equal(out.conservation.layerSum, sum);
  assert.equal(out.conservation.coordRoleSum, sum);
  assert.equal(out.conservation.delta, 0);
  assert.equal(out.conservation.displayDelta, '$0.000000');
  assert.equal(layers.ownerDirect.sessions, 2);
  assert.equal(layers.ownerDirect.humanMsgs, 4);
  assert.equal(layers.ownerDirect.mailWakes, 21);
  assert.equal(layers.ownerDirect.over50Cost, 4);
  assert.deepEqual(layers.ownerDirect.mailGe10, { sessions: 1, cost: 10 });
  assert.equal(layers.pureBot.sessions, 3);
  assert.equal(layers.pureBot.humanMsgs, 0);
  assert.equal(layers.pureBot.mailWakes, 11);
  const groups = Object.fromEntries(layers.pureBot.byBotModel.map((g) => [`${g.bot}|${g.primaryModel}`, g]));
  assert.equal(groups['Lead|frontier-model:high'].sessions, 3);
  assert.equal(groups['Lead|frontier-model:high'].cost, 6);
  assert.equal(groups['Lead|frontier-model:high'].over50Cost, 0.5);
  assert.equal(layers.automationPatrol.lookAround.sessions, 1);
  assert.equal(layers.automationPatrol.lookAround.cost, 0);
  assert.equal(layers.automationPatrol.otherPatrol.sessions, 1);
  assert.equal(layers.automationPatrol.otherPatrol.humanMsgs, 2);
  assert.equal(layers.broadcastBody.humanFollowUp.sessions, 1);
  assert.equal(layers.broadcastBody.humanFollowUp.cost, 6);
  assert.equal(layers.broadcastBody.humanFollowUp.humanMsgs, 4);
  assert.equal(layers.broadcastBody.dpskMaxRun.sessions, 1);
  assert.equal(layers.broadcastBody.dpskMaxRun.cost, 0.5);
  assert.equal(layers.broadcastBody.other.sessions, 1);
  assert.equal(layers.broadcastBody.other.cost, 2);
  assert.equal(layers.broadcastBody.humanFollowUp.cost + layers.broadcastBody.dpskMaxRun.cost + layers.broadcastBody.other.cost, layers.broadcastBody.cost);
  const bad = buildCoordBreakdown(sessions, sum + 0.5);
  assert.equal(bad.conservation.delta, 0.5);
});
