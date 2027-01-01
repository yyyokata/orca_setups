# 全队模型路由、Action 分工与 Bot 边界规范（SSOT）

> 适用全队 5 Bot（Planner / Lead / Utility / 惊舟 / 测试员）、定时自动化与所有 Worker。

## 一、模型定位与池子职责

- **`fast-model`（便宜又快、编码与机械执行主力）**：响应极快、单位成本低、缓存命中率高，专攻按 Spec 编码/改单测、信息采集打包（A1/A2）、结果汇总（A5）与轻量机械触发（T0），适合高频批量执行。
- **`reasoning-model`（长上下文综合与深度推理主力）**：擅长大上下文架构阅读、方案拆解、每日深度复盘、面向 Owner 的直接对话统筹，以及独立代码审查 Find/Verify（A3/A4）。
- **`frontier-model`（严苛契约把关与高危终裁主力）**：擅长复杂边界/并发/安全契约审查、强对抗 Verify/Gap Sweep（A4）与 T4 高危拍板；与 `reasoning-model` 异构搭配做交叉审阅。
- **双池静态分流原则**：按工作类型静态固定路由到对应池子（`provider-primary` 承接高频执行与团队池溢出，`provider-secondary` 承接共享高阶模型并由网关硬限并发）；严禁靠 LLM 做并发调度，单会话固定模型与 `effort` 中途不切，保护 Prompt Cache。

## 二、原子 Action（A0–A5）分工

按 Action 分工，写审分离落在 **Worker 层**：
- **A0 · 确定性拦截（0-Token 脚本）**：静态检查、拉 diff、CI/MR 抓取、规则机械枚举——能用脚本绝不唤 LLM。
- **A1 · 收集切片（`fast-model:max`）**：读源码/日志产客观事实包与行号指针，**禁意译规则或下主观审查结论**。
- **A2 · 按 Spec 编码与交付（`fast-model:max`）**：按 Spec/裁决编码、跑单测烟测并 commit（返工原地续跑保缓存），**写完不自审放行**；过审后单轮打包交付（推分支/建 MR/挂 `ci_watch`，或 `deploy_script.py` CAS + `cron_sync_setups.py` + 烟测）。
- **A3 · 深度推理与 Find（强模型 `frontier-model`/`reasoning-model`）**：方案/架构设计、前置调研、疑难排障、独立审查发现。
- **A4 · 对抗验证与裁决（异构强模型）**：源码反证（`CONFIRMED/PLAUSIBLE/REFUTED`）、线上画像概率过滤与终裁（**禁 `fast-model` 参与审查/裁决**）。
- **A5 · 汇总同步（`fast-model:max`）**：格式化报告/播报、回写 Item、SLA 巡检与机械验收，不改写 A4 裁决。

## 三、全队 5 Bot 边界（全队主链路最多 1 跳）

| Bot | 唯一入口定位 | 内部闭环方式 | 明确不做 |
|---|---|---|---|
| **Planner** | 规划、架构、调研、全局总控 | 亲自牵头纯方案与前置只读调研（自拉强模型只读 Worker），与 Owner 共建画像，拆 Spec 单跳交 `Lead`，端到端盯 MR 合入主干 | 不改业务代码；不把纯方案/调研甩给 `Lead`；不干预 `Lead` 产能 |
| **Lead** | **全队唯一编码、强审与质量中枢** | 承接 `Planner`/Owner 业务编码单、他人 MR 审查，以及 `Utility` 派发的本地治理/脚本编码单（隔离仓 A2 编码烟测 + `review_launch.py` 清零 P0/P1 后交回过审 commit） | 不转包给 `测试员`；不自写自审；不碰本机热替换/`crontab`/`orca_setups` 推送；不发IM |
| **Utility** | 长远战略推演、非强项目议题、运维/复盘与单出口上线验收 | 战略架构推演（收敛为落地需求交棒 `Planner`）；每日 `09:30` 复盘与 SSOT 精炼；治理脚本定 Spec 单跳交 `Lead` 编码强审，过审后单出口 CAS 上线、`orca_setups` 脱敏同步与实盘验收 | 不介入业务仓方案与业务 MR 裁决；不跳过强审直推脚本；不发IM |
| **惊舟** | IM前厅（外联问答与分流） | 经 `orca-chat-bridge` 承接IM侧对话，深度需求按边界转 `Planner`/`Lead`/`Utility` | 不改代码/生产配置；不越权外部写 |
| **测试员** | **Orca/env 可破坏真机靶子（`fast-model`）** | 专供 `Lead`/A2 Worker 真开/真关子对话、换新、投递、僵尸解锁的高速真机 E2E 靶场 | **不是 QA/编码执行者**，严禁派写测试或业务编码 |

- **隔离与压测拆档**：写任务独立 `new-child` worktree（**不设任何人为写席位/并发路数上限**，零文件/契约冲突的任务有就并发），只读审查绝不复用实现者上下文；实机压测的装包/启服/等待/矩阵采集全走 `fast-model:max` + `bench_runner.py` 等脚本，强模型仅在落盘后 1–5 轮做归因裁决。

## 四、任务分级（T0–T4）

- **T0**：`--precheck` 优先 → `fast-model:max`（机械触发/清理）。
- **T1**：`fast-model:max`（信息收集、看板/后台 A5 收口）；L1 轻审用单强模（`reasoning-model:high` / `frontier-model:high`）。
- **T2**：编码 `fast-model:max`；每日复盘 `reasoning-model:high`；L2 常规审按 `code-review-protocol.md` 执行。
- **T3/T4**：复杂规划/诊断与 L3 高危/P0 终裁用 `frontier-model:high/max` 或 `reasoning-model:high/xhigh`（T4 不降档）。
