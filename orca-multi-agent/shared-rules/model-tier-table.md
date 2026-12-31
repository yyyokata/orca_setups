# 全队模型路由、Action 分工与 Bot 边界规范 v2.1（唯一事实 SSOT）

> 更新日期：2026-12-28（Owner 拍板：严禁靠 LLM 当并发交警；Magpie `auto/frontier-model` 团队池并发上限临时提至 8，待定稿固定按工作类型分流个人池方案；Worker 派单须标 `[action:A0..A5]`；其余规范见 `shared-rules/INDEX.md`）
> 适用范围：全队核心 3 业务/运维 Bot（Planner / Lead / Utility）+ 惊舟（IM前厅）+ 测试员（Orca/env 可破坏真机靶子）、所有 Orca 周期自动化及 Worker 派发。

## 一、模型定位与池子职责

- **`fast-model`（便宜又快、编码与机械执行主力）**：响应极快、单位成本低、缓存命中率高，专攻按 Spec 编码/改单测、信息采集打包（A1/A2）、结果汇总（A5）与轻量机械触发（T0），适合高频批量执行。
- **`reasoning-model`（长上下文综合与深度推理主力）**：擅长大上下文架构阅读、方案拆解、每日深度复盘、面向 Owner 的直接对话统筹，以及独立代码审查 Find/Verify（A3/A4）。
- **`frontier-model`（严苛契约把关与高危终裁主力）**：擅长复杂边界/并发/安全契约审查、强对抗 Verify/Gap Sweep（A4）与 T4 高危拍板；与 `reasoning-model` 异构搭配做交叉审阅。
- **双池静态分流原则**：按工作类型静态固定路由到对应池子（`provider-primary` 承接高频执行与团队池溢出，`provider-secondary` 承接共享高阶模型并由网关硬限并发）；严禁靠 LLM 做并发调度，单会话固定模型与 `effort` 中途不切，保护 Prompt Cache。

## 二、可用模型与合法 effort 唯一表（实测核验）

| 简称 | Orca `--model` 基础 ID（**严禁自带 `:effort` 后缀**） | 合法 `--effort` 值 | 定位 |
|---|---|---|---|
| `fast-model` | `provider-primary/fast-model[1m]` | **全队统一仅用 `max`**（废弃 `low`/`high`；同价同速，TTFT 0.6s / 命中 97.4%） | A1 收集打包、A2 按 Spec 编码、A5 汇总整理、T0 机械触发器、`haiku`/`SMALL_FAST` 槽位 |
| `reasoning-model` | `provider-secondary/reasoning-model[1m]` | **`low` / `medium` / `high` / `xhigh`**（**无 `max`**） | 长上下文架构阅读、方案综合、深度复盘、A3/A4 对抗审阅 |
| `frontier-model` | `auto/frontier-model[1m]`（先走 `provider-secondary` 限 8 并发，溢出走 `provider-primary`；固定走个人池任务可显式指定 `provider-primary/frontier-model[1m]`） | **`high` / `max`**（`sonnet` 槽位试切 `high`；高危终裁显式 `max`） | 严苛契约/并发边界把关、复杂统筹、A3/A4 对抗审阅与 T4 终裁 |

> **配置红线**：① **区分两类 CLI 模型 ID**：`orca orchestration worker-start` 传 `--effort` 时 `--model` 必须用基础 `[1m]` ID（绝不带 `:max`/`:xhigh`/`:high` 后缀）；而 `orca bot set` 配置 Bot 默认模型时须使用 `orca agent models --agent claude` 列出的合法带后缀 ID（如 `provider-secondary/reasoning-model:high[1m]`、`provider-primary/fast-model:max[1m]`、`auto/frontier-model:high[1m]`）；② 任务级路由按会话固定，**严禁单会话中途切模型**（否则 Prompt Cache 归零）；③ **派单结构化打标**：开发/整改派单仅标输入 `[scope:small|medium|large]`（非改代码标 `[review:none|design]`，已废弃 `[review:auto]` 且禁手写 `[review:L?]`）；Worker 派发必带 `[action:A0|A1|A2|A3|A4|A5]`（例如 `[scope:medium][tier:T2|action:A2|m:fast-model-max]`）；`[review:L0|L1|L2|L3]` 仅由 `~/.orca/bots/shared-rules/review_launch.py` 算档后自动贴标。

## 三、原子 Action（A0–A5）× 模型能力边界（全队通用）

**按 Action 分工，不按 Role 切块**；写审分离与模型切换落在 **Worker 层**，不靠跨 Bot 传话实现：

| 原子 Action | 职责 | 默认执行体 | 硬边界 |
|---|---|---|---|
| **A0 · 确定性拦截** | `--precheck`、拉 diff、静态分析、CI/MR 状态抓取、规则机械枚举 | **脚本（0 Token）** | 能用脚本绝不唤 LLM |
| **A1 · 信息收集与切片打包** | 读代码/日志/远端记录，产客观事实包、RepoMap、callers/callees 索引、原文原则切片 | **`fast-model:max`** | **只输出客观事实与源码指针，严禁意译规则或下主观缺陷/精简结论** |
| **A2 · 按 Spec 编码与 CI** | 业务实现、已裁决缺陷整改、单测/脚本、无 rebase 对齐重放、推分支跑原生 CI | **`fast-model:max`** | 严格按 Spec/裁决改，**写完不自审放行**；返工原地续跑原编码 Worker 保缓存 |
| **A3 · 深度推理与发现** | 方案/架构设计、前置调研、疑难根因诊断、**同 Subject 独立审查 Find** | **强模型（`frontier-model` / `reasoning-model`）** | 涉及设计、架构精简、语义/性能判断一律由强模型承担 |
| **A4 · 对抗验证与裁决** | 三态源码反证（`CONFIRMED/PLAUSIBLE/REFUTED`）、核对线上画像概率、Gap Sweep、硬分歧终裁 | **异构强模型（`frontier-model:high/max` / `reasoning-model:high/xhigh`）** | **严禁 `fast-model` 参与审查/裁决/架构精简或单人放行**；缺线上画像禁以“概率未知”抹除 |
| **A5 · 汇总同步** | 合并多方结论、格式化报告/评论、写回 Item/归档、播报、定时验活、SLA巡检、机械上线收口 | **`fast-model:max`** | 只做整理与转译，不改写 A4 裁决口径；**禁止 `reasoning-model:high` 与 `--runs-in chat`**；纯 Bot 后台机械收口一律 A5 automation/Worker |

## 四、全队 Bot 边界与最小跳数（核心 3 业务/运维 Bot + 惊舟 + 测试员，已撤编 `Coder`）

原则：**谁接单谁在内部按 Action 拉独立 Worker 闭环，全队主链路最多 1 跳**，消除多层传话的冷启动 Token、上下文失真与 SLA 假等待：

| Bot | 唯一入口定位 | 内部闭环方式 | 明确不做 |
|---|---|---|---|
| **Planner** | 规划、架构、调研、全局总控 | 亲自牵头纯方案/架构设计与前置只读调研（自拉强模型只读 Worker），与 Owner 共建线上画像，拆 Spec（标 `[scope:small\|medium\|large]`，禁手写 `[review:L*\|auto]`）后**单跳交 `Lead`**，端到端盯 MR 合入主干 | 不改业务代码；不把纯方案/调研甩给 `Lead` |
| **Lead** | **全队唯一编码、强审与质量中枢** | 承接 `Planner` 派发的业务/MR 单、Owner 直连的明确编码小活、他人 MR 审查、复杂排障，以及 **`Utility` 派发的本地治理/脚本/Hook 编码单（隔离 staging 仓完成 A2 编码烟测 + `review_launch.py` 独立强审清零 P0/P1 后交回已过审 commit）**；在同一个 Item 内按 Action 直拉隔离 Worker 直至收口 | 不把主线编码转包给 `测试员`；不自写自审放行；不触碰本机生产热替换、`crontab` 或 `orca_setups` 公开仓推送 |
| **Utility** | 非项目日常、元治理与单出口上线验收 | 工具/环境排查、只读观测/度量与每日 `09:30` 细粒度晨报复盘、治理需求 Spec 拆解、以及**本地单出口上线与验收**（即日起新治理编码单统一单跳交 `Lead` 隔离编码与强审，Utility仅原地收口既有存量单、不再维护第二套编码流程；过审 commit 交回后由 1 轮 `fast-model:max` A2 执行 `deploy_script.py` CAS 原子上线 + `cron_sync_setups.py` 脱敏同步 + 低档位 `+2h` 实盘验收） | 不介入业务方案与业务仓代码审阅裁决；不跳过强模型审阅直推运维代码；不再自建独立编码/审阅流水线 |
| **惊舟** | IM前厅（外联问答与信息分流） | 通过 `orca-chat-bridge` 承接IM侧对话与轻量咨询，需要深度研判或代码/治理落地时按边界转交 `Planner` / `Lead` / `Utility` | 不直接改代码/生产配置；不越权执行外部写操作 |
| **测试员** | **Orca/env 真实靶子沙箱 Bot（`fast-model`，可破坏目标）** | **不是 QA/编码执行者**（编码与跑测试由 `Lead`/A2 Worker 完成）；`测试员` 专作真实 Orca 状态交互的**可破坏靶子**——凡涉及关闭子对话、僵尸解锁、Home 换新、跨 Bot handoff/reply、播报/告警投递等改动，由测试执行方直接以 `bot:测试员` 的真实 Home/子对话为靶子（如 `--bots 测试员`）真开、真造阻塞、真 `--live` 关闭/换新/投递并核验真实 Orca 状态 | 严禁把写测试脚本、跑 unittest 或业务/主线编码派给 `测试员`；不改生产代码与外部写操作 |

> **写席位与盲审隔离**：写任务一律独立 `new-child` worktree，同仓每批 3～4 写席位；只读审查不占写席位，且绝不复用实现者上下文。
> **实机压测与环境准备拆档**：装包、清盘、下模型、启停服务、轮询等待与矩阵采集等机械步骤一律走 `fast-model:max` + `local-debug-helper`/`serving-performance`/`jump-remote-session` 既有脚本（禁止用 `reasoning-model`/`frontier-model` 手敲百轮 SSH/`sleep`）；强模型仅在采集落盘后用 1–5 轮做指标归因与裁决。
> **模型路由边界**：A5 与纯 Bot 后台机械收口（播报/定时验活/SLA 巡检/机械上线收口）仅用 `fast-model:max`，禁 `reasoning-model:high` 与 `--runs-in chat`；协调层仅 Owner 直接对话、跨项目方案决策、每日复盘可用 `reasoning-model:high`。Automation/Worker 的 M1/M2 已由 `pre_bash_guard.py` 物理硬门禁，不靠口头督促：automations create 及 edit 传 `--agent`/`--model`/`--effort` 任一路由参数即须成对显式传非空 `--model` 与 `--effort`（纯改 `--trigger`/`--disabled`/`--prompt` 等不受限；拒空值、拒 `--runs-in chat`）；Worker 派发须带 `[action:A0..A5]` 或 `[tier:...|action:A*|...]` 并显式传 model/effort（A1/A2/A5 仅 `fast-model:max`，A3/A4 仅 `review_launch.py`）。
> **A2 两段打包交卷**：`Lead` / `Utility` 的 A2（`fast-model:max`）在单轮内打包完成「编码 + 语法/单测/最小烟测 + commit 回报 `BASE..HEAD`」；过审后交付段同样单轮打包完成（Utility侧：`deploy_script.py` + `cron_sync_setups.py` + 线上只读烟测；Lead侧：推分支 + 建/更 Draft MR + 挂 0-Token `ci_watch.py`），禁止协调者拆多轮手跑。

## 五、任务分级（T0–T4）与灰度实验矩阵（G1–G4）

- **T0（机械触发/清理）**：`--precheck` 优先 → `fast-model:max`（严禁强模型）。
- **T1（信息收集/轻核验）**：收集统一 `fast-model:max`；看板/讨论单等后台机械收口纳入 A5 automation/Worker（**`fast-model:max`**），不得以“轻判断”为由继承 `reasoning-model:high` 或 `reasoning-model:medium`；L1 轻审进 **G2**（`reasoning-model:high` vs `frontier-model:high`）。
- **T2（标准编码/常规复盘/L2 审阅）**：编码固定 `fast-model:max`；每日复盘 Stage 2 用 `reasoning-model:high`；L2 常规审按 `shared-rules/code-review-protocol.md` 执行（G3 对照 `frontier-model:max` vs `frontier-model:high` vs `reasoning-model:high`）。
- **T3（复杂规划/诊断/L3 高危审阅）**：规划与多文件诊断进 **G4**（`frontier-model:high/max` vs `reasoning-model:high/xhigh`）；L3 审阅按 `code-review-protocol.md` 执行。
- **T4（P0 终裁/高危变更）**：`frontier-model:max` 或 `reasoning-model:xhigh`（不参与降档灰度）。
- **灰度打标**：开发输入标 `[scope:small|medium|large]`，审查结果由 `review_launch.py` 自动贴 `[review:L0|L1|L2|L3]`，配 `[tier:T0..T4|bucket:G1..G4|m:fast-model-max|reasoning-model-med|reasoning-model-high|reasoning-model-xhigh|frontier-model-high|frontier-model-max]`；仅按实际返工率与漏检率评估，漏检真实 P1 ≥ 1 次立即回滚升档。

## 六、关联 SSOT 指针（禁止在此重抄）

- 代码审查协议（3 Subject × 4 Action、L1–L3 配法、按需原则切片）：`~/.orca/bots/shared-rules/code-review-protocol.md`
- 共建线上实际情况画像：`~/.orca/bots/shared-rules/production-reality-profile.md`
- 工程防死锁硬门禁与外部写授权边界：`~/.orca/bots/shared-rules/ops-and-ci-gates.md`
- 降噪、Rollover、Home 免请示换新阈值与子对话清理：`~/.orca/bots/shared-rules/context-noise-rules.md`
- 文档防膨胀天花板与三层 SSOT 边界：`~/.orca/bots/shared-rules/doc-hygiene-and-ssot.md`
