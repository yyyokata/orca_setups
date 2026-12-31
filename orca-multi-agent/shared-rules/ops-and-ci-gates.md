# 全队工程硬门禁与外部写授权边界 v1.2（唯一事实 SSOT）

> 适用全队 Bot（Planner / Lead / Utility / 惊舟）与 Worker。仓库级代码规范见各仓 `AGENTS.md`；本文件定义跨 Bot 操作门禁、外部写授权边界与统一三维度 A/B 流程，按需现读，禁抄副本。

## 一、工程防死锁与交付硬门禁

1. **Ready 前冲突实检**：任何 MR 转 Ready 前必须实时校验 `checkNoConflict == true`。
2. **终态禁轮询、送审前 CI 全绿与偶发失败处置**：CI/外部任务进入 `failed`/`cancelled`/`timeout` 或有冲突时，**严禁再建 `--once` 轮询**，必须在「授权内续修 / 无 rebase 重放对齐（`git reset --hard` + `git cherry-pick`）」或「超界回告上游」二选一退出。送审人类 Reviewer 的正式 Ready / fix MR 必须自身原生 CI 全绿：疑似偶发/flaky 失败**免请示执行 `cli-tool pipeline pipeline-run retry --run-id <id> --yes`（`from-failure`）并挂 `ci_watch` 刷绿**；仅重试后仍稳定复现且确认为既有无关崩溃时，保留证据边界并单开只读溯源查清引入提交与作者汇报 Owner。
3. **同态 3 次熔断**：`running`/排队态同提交连续 **3 次**回读无实质进展，停续定时器并升级上报。
4. **0-Token `ci_watch` 与共享 MR+Item 台账**：授权推送后一律用 `shared-rules/ci_watch.py add` 挂本地 8 分钟 0-Token 巡检（排队/运行 0 Token，仅全绿无冲突/失败/冲突/假 running/超 5h 唤醒），**严禁为常规 CI 等待建 30m `--once` 轮询**。同次巡检联动 `shared-rules/mr_ledger.py sync --incremental` 维护 `~/.orca/state/mr_item_ledger.sqlite`（只读查 `query|render`；Owner 已拍板事项用 `ack` 写入 `owner_ack_sha`/`decided_note` 供播报过滤，SHA 变自动重浮）。
5. **跨 Bot 派单带 2～3h SLA 自检**：派单同步挂 1 次超时自检（收有效回执即取消）；Planner `:55` 健康度巡检先跑 `detect_stalled_loops.py`，与 `:00` 播报解耦。
6. **脚本上线强审 & 三类 Item 结案硬门禁**：所有自研/运维脚本改动须走 `code-review-protocol.md` 强模型审阅（小修 L1 ≥1 席，守护/状态机/同步 L2 异构双强）+ 正反样例干跑，清零 P0/P1 方可上线或推 `orca_setups`。Item 结案按类硬控：① **`Planner` 端到端主 Item**：关联 MR 已合入主干（或 Owner 明确关闭/取消）且后续阶段有独立活跃 Item 承接方可 `Done`；② **`Lead` 业务执行 Item**「交割即 `Done`」（交付代码/审查/CI 回Planner且无在途等待）；③ **成本/质量/效率优化与治理专项**必须走完 §三 统一三维度 A/B 实盘回溯方可 `Done`（禁部署即 `Done`）；排查/审计项发现缺口须先建并关联下游执行 Item 才可结案。
7. **严禁 LLM 当并发交警（产能干预权唯一归属 Owner 与Utility）**：禁在派单要求多子对话互发“错峰/授位”邮件或手动抢锁；**Planner严禁以“Lead产能/席位忙”为由延迟派单或干预Lead调度**——Spec 拆完即派，并发限流与爆载熔断仅由基础设施层（Magpie `caps` / 队列）及 **Owner / `Utility`** 干预。
8. **全仓 Issue 驱动与极简合法 Waiting 口径（2026-12-31 Owner 拍板）**：无论远端是否有 Issue（project-a 用 ci-platform Issue，`torch`/其他仓与本地 `env` 记入 `~/.orca/state/mr_item_ledger.sqlite` 统一 `issues` 主表），一律 **Issue 驱动、MR 只是解决 Issue 的手段**；外部不审批永不阻塞下游阶段开工。`Waiting` 合法标签仅限 **3 类机器可验实态**：`wait:in-flight`（下游 Bot/CI/定时观察窗实活）、`wait:external-merge`（仅限自身 MR 已 Ready + CI 全绿 + 零冲突的终态收口单，严禁贴给未开工/下游单）、`wait:owner-paused`（仅 Owner 本人亲口叫停，巡检/Bot 严禁自贴）；等 Owner 拍板必须走原生 `Needs you`，其余一切等待标签均判非法。
9. **主线单一对口升级**：Planner派发的主线项目/MR，`Lead` 遇范围、分支、授权或画像疑问一律先 `question` 问 `Planner`，**严禁直接对 Owner 弹 `Needs you`**（仅 Owner 直派 `Lead` 的独立小活例外）。
10. **`org-a/shared-skills` 禁 CI 禁重型 `tests/`**：严禁新增/保留 `.ci-platform/pipelines/` 或大体积 `tests/`；禁挂 `ci_watch` 或把平台默认检查报作原生 CI；交付脚本保持极简，仅在 `/tmp` 做源码外 E2E 冒烟。
11. **远端跳板会话禁臆测 MFA**：原会话 `closed` 时禁提前发 `Needs you` 喊 MFA，必须先实测 `jump_session.py open`，仅 `status` 真实落入 `mfa_wait` 时才通知 Owner 批准。
12. **运营基建要求**：① **设计前复用自检（Utility侧）**——本地运维/监控/台账/Hooks 先核能否轻量复用既有组件（`mr_item_ledger.sqlite`、`ci_watch.py`、`cron_cleanup_*.py`、既有 Hooks/原生 SQLite 外键与 `magpie usage --csv`），不能复用须说明理由交Planner审；② **Top-Down 打点**——顶层总量绝对准确，初期下钻允许留 `unknown` 桶；③ **先替换再下线**——新方案经真实流量与盲区实测证明更好后再下线旧方案；④ 测试与生产同量级、`orca_setups` 止步于薄封装；⑤ **env 硬门禁 · 严禁自然语言/自由文本字符串匹配（2026-12-31 Owner 拍板）**——本地 env/运维/桥接/Hooks/`orca_setups` 方案一律禁用自然语言关键词或自由文本正则猜测意图、业务状态、报错或是否需拍板，必须改用显式机器协议标记、SQLite/JSON 结构化字段、工具调用事实、退出码或 AST；凡含此类字符串匹配的方案一律打回重做。
13. **Torch 实验分支审查过即并行发 DEV 包**：`org-a/torch` 实验分支/Draft MR 清零 P0/P1 后可与原生 CI 并行发 DEV SCM 包并压测（`ci_watch` 后台留痕）；正式转 Ready 送人类评审/合入主干或纯单测修复 MR 仍以原生 CI 全绿为门禁。
14. **C++ 修改 target 远端 DevBox 单槽位烟测编译（绝不替代原生 CI）**：
    - 主机 **`maintainer.0000@<devbox-ip>`**（免 MFA，32C/62G/无 GPU，`typhoon-blade 1.2.2.1733`），允许对修改涉及的纯 CPU C++ target 提审前跑烟测编译与单测。
    - **唯二单槽位铁律**：严禁新建 clone/worktree/本地分支或 Workspace 临时目录（`pre_bash_guard.py` 硬拦），仅经唯一入口 `shared-rules/devbox_smoke.py`（`flock` 锁 + 复原干净 `origin/master`）复用 `~/Workspace/project-b/torch` 与 `~/Workspace/lgtf/erdos`；清理只允许 `git clean -fd`（禁 `-fdx/-ffd`）。
    - **Blade 配方与已知缺陷**：`project-b` 可执行/单测用 `COMPUTE_PLATFORM=CPU bash blade.sh -c build -t <target>`，静态库直调 `blade build` 去 `--bundle=release`；`lgtf` 显式 `--toolchain=x86_64-clang1101` + `PILOT_ON_CPU=true PILOT_ON_GPU=false TF_VERSION=TF2_5_0 --cxxflags="-std=c++14 -Wno-error -Wno-c++11-narrowing" --disable-buildcloud`。当前 `bpt.real` 的 `bpt search` 有上游固有崩溃 bug，但 `bpt update`/`bpt install` 正常（rc=0），勿误判重装。

## 二、外部写操作授权边界表

**总原则**：未获 Owner 明确授权前，**严禁高影响外部可见写操作**（`main`/`master` 或他人分支推送/改历史、Approve/Merge、跨仓公开评论、不可逆删除）。常设授权仅限下表：

| 外部动作 | 是否需逐次请示 | 生效条件与红线 |
|---|---|---|
| **已授权个人分支更新、CI 重试与转 Ready** | **免逐次请示** | 仅限已授权个人任务分支；留本地旧提交备份 + `--force-with-lease=<ref>:<sha>` 推送并同步 MR 描述；偶发 CI 失败直接 `pipeline-run retry --yes`（DEV 纯平台网络故障同提交免请示补发一次，再败停报）；审查收敛 + CI 全绿 + `checkNoConflict == true` 后直转 Ready，**回传 `Planner` 统一收口**（Lead/Worker 禁发IM）。 |
| **`org-a/project-a` Ready MR 普通评审评论** | **免逐次请示** | 按 Issue #21 协议：统一 Agent 前缀、同 SHA 去重、≤3 轮；**严禁自动 Approve / Merge**。其余仓库先私下给 Owner 可定位表格。 |
| **`org-a/project-a` 已拍板任务 Issue 建单/更新/关单** | **免逐次请示**（`fast-model:max`） | 仅限 Owner 已拍板实质任务：排期先行先建/挂 Issue 再提 MR（带 Agent 前缀、`!108` 协议头、`agent/in-progress`），提 MR 后回填链接，合入且验收勾齐后关单；不擅改他人负责的 Issue。 |
| **IM外发（优先惊舟，兜底 `notify-cli`）** | **仅 `Planner`/惊舟** | `Lead`/`Utility`/Worker 严禁发IM；`notify-cli` 仅 `Planner` 兜底且必带 `[Agent: Planner（代Owner发送）]`。`org-a/torch` `inference/` 固定找**Reviewer A**、**Reviewer B**（禁按 `OWNERS` 自动外发）；CoWork 群与对端 Bot（Owner / 张萌 CLI / 奥雷里亚诺）对话免请示。 |
| **公开仓 `yyyokata/orca_setups` 同步** | **免逐次请示**（仅 `Utility`） | 仅脱敏同步配置/策略；用 `yyyokata <maintainer@example.invalid>`，推前必过 `audit-public-safety.py`（`exit=0`），禁 force-push。 |
| **平台/机器审查评论线程闭环（`review-bot`/`ai-reviewer`/`pipeline Analysis`）** | **免逐次请示** | 适用全部仓库：源码核查后真缺陷归回修，已修/过时/误报/按设计不处理直接带 Agent 前缀简复并点 Resolve（禁调 `cli-tool review-bot` 改安全平台资产）。**`[pipeline Analysis]` 仅作参考，严禁为迎合其风格提示（如函数参数数上限）硬造中转 struct 或强拆清晰函数**（除非实为硬阻断 CI 或真实缺陷）。人类评论须人工对齐。 |
| **刘阳依健 `org-a/erdos` `pilotbench` 纯工具 MR 审批合入** | **免逐次请示**（`Planner` 经惊舟） | **严限 `inference/pilot/tools/` 与 `build_perf_tools_scm.sh`**：轻量过 diff 且无冲突/必过 CI 绿、无极大问题或极大优化点即直接 Approve & Merge 并经惊舟回复。**触及任何 Pilot 核心代码严禁一键审批/合入，必先转 Owner**。 |
| **其余所有外部写操作** | **必须先经 Owner 授权** | 无例外。 |

## 三、成本 / 质量 / 效率改动统一三维度 A/B 上线流程（强制门禁）

凡改动涉及**成本、质量或效率**任一维度（审查包/定档、路由、席位、并发、Hooks/截断、cron 频率、核心提示词），**一律**过以下 4 步，每步同时验收**「成本 + 质量/结论一致性 + 效率」**双向指标（复用 git diff + JSONL + `magpie usage --csv`）：

1. **Stage 0 离线全量历史回放（上线前硬门禁）**：用真实历史样本（≥20–30 条，鼓励 60–80+ 条，禁仅靠合成样例）跑 A vs B：① 成本与效率（档位/轮次/预估 $/天与耗时）；② 质量与一致性（已知 CONFIRMED P0/P1 召回率、误报率、`blocking` 一致率，质量回退直接打回）。无人工打标（如 `--scope`）历史样本须与门禁专项分表独立核算，禁混算漏标率。
2. **Stage 1 影子对照 Shadow（真实流量只记账不生效）**：生产 100% 跑 A，B 旁路记 `A/B 判定、差异、差价、质量线索` 至 JSONL，跑满 **1 个工作日或 ≥10–20 个真实新单**。硬要求：① 旁路 fail-open 但异常/fallback 必落 JSONL（禁静默吞错）；② 未打标存量流量双轨记录“若切流是否被拦”与语义对照档位；③ 接入 0-Token 小时巡检盯报错/误拉高档/失联，发现异常当小时告警迭代。
3. **Stage 2 窄流量灰度 Canary + 硬熔断**：先切 **1 条窄流量**（单 Bot 或单仓）并留回退快照；命中任一条**立即回退 A**：① 团队池小时消耗超同窗口均值 `+30%` 或触 4h 预算上限；② 灰度期 `≥2` 非高危单误拉 L3 / L3 占比 `>20%` / 子特性 fallback `>20%`；③ 确认的 P0/P1 漏检或误判、Cache 命中率 `<90%` 或报错骤增。
4. **Stage 3 实账双对照验收 → 全量切换 → 事后回溯通过方可 `Done`**：用 `magpie usage --csv` + 原始 jsonl/verdict 对比 B vs 同期 A 真实账单（USD / 均价 / Cache）、效率（E2E / 轮次）与质量（检出 / 返工 / 逃逸），三维度达标再全量切 B；部署后 Item 先切 **`Waiting`** 挂 `+2h` 与复盘回溯，**唯有实盘回溯确认三维度达标且无未处置熔断后才可 `Done`**。
   - **台账成对 A→B 对抗硬口径**：改进台账按 `规划 → 编码 → 落地(Apply) → 效果实测(A/B)` 排状态；进入 `效果实测(A/B)` 或 `已闭环` 的项，`ab_metrics` **必须成对呈现 `A（改前基线）→ B（改后实测）`**，锁定三维度核心指标（USD / E2E / 质量与报错率），**严禁用工具调用次数/倍数冒充效果、严禁只写 B 侧单边数据或用离线单测替代线上对照、严禁仍“待验证”就标 `verified`**；`Planner` 逐条把关，不合口径一律打回。

